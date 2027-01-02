'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ChangeEvent, DragEvent, KeyboardEvent, MouseEvent } from 'react';
import { useRouter } from 'next/navigation';
import { LoadError, LoadingState } from '@/components/AsyncState';
import ClipCard from '@/components/ClipCard';
import ContextMenu from '@/components/ContextMenu';
import type { MenuItem } from '@/components/ContextMenu';
import { api, type ClipSource } from '@/lib/api';
import type { Clip, JobBatch, Project } from '@/lib/api';
import { getRetentionText } from '@/lib/retention';
import { refreshClips, useClips } from '@/lib/stores/clips';
import { refreshJobs } from '@/lib/stores/jobs';
import { useOrgs } from '@/lib/stores/orgs';
import { useDefaultOutputConfig, useDefaultParams } from '@/lib/stores/settings';
import { toast } from '@/lib/stores/toasts';
import { leftOutMessage } from '@/lib/leftOut';
import { projectClips, tickedClips } from '@/lib/clipSelection';
import { useLiveUpdates } from '@/lib/useLiveUpdates';
import UploadModal from './UploadModal';
import { UPLOAD_ACCEPT } from './uploadFormats';
import { useClipUpload } from './useClipUpload';
import { stateLabel } from '@/lib/utils';
import styles from './page.module.css';

const STATES = ['RAW', 'READY', 'COMPLETE', 'ERROR', 'EXTRACTING', 'MASKED'];
const COLLAPSED_KEY = 'ck:collapsed_projects';
const SEPARATOR: MenuItem = { label: '---', action: () => {} };

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

function errMsg(e: unknown): string {
	return e instanceof Error ? e.message : String(e);
}

function loadCollapsed(): Set<string> {
	try {
		const raw = localStorage.getItem(COLLAPSED_KEY);
		return raw ? new Set(JSON.parse(raw)) : new Set();
	} catch {
		return new Set();
	}
}

function saveCollapsed(s: Set<string>) {
	localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...s]));
}

function matchClip(c: Clip, q: string, projectName: string, stateFilter: string): boolean {
	if (stateFilter !== 'all' && c.state !== stateFilter) return false;
	if (q && !c.name.toLowerCase().includes(q) && !projectName.toLowerCase().includes(q)) return false;
	return true;
}

export default function ClipsPage() {
	const router = useRouter();
	const allClips = useClips((s) => s.clips);
	const retentionPolicy = useClips((s) => s.retentionPolicy);
	const activeOrgId = useOrgs((s) => s.activeOrgId);
	const [now, setNow] = useState<number | null>(null);

	useEffect(() => {
		setNow(Date.now() / 1000);
	}, []);

	const retentionPolicyHint =
		now != null ? getRetentionText({ policy: retentionPolicy, now }).policyHint : null;

	const [projects, setProjects] = useState<Project[]>([]);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState<string | null>(null);
	const [dragOver, setDragOver] = useState(false);
	const [creatingProject, setCreatingProject] = useState(false);
	const [newProjectName, setNewProjectName] = useState('');
	const [showCreateForm, setShowCreateForm] = useState(false);

	// Drag state for visual drop zones
	const [draggingClip, setDraggingClip] = useState(false);
	const [dropTargetProject, setDropTargetProject] = useState<string | null>(null);
	const [dropTargetClips, setDropTargetClips] = useState<string | null>(null);

	// Multi-select
	const [selectedClips, setSelectedClips] = useState<Set<string>>(new Set()); // clip root_path
	const selected = tickedClips(projects, selectedClips);
	const hasSelection = selected.length > 0;

	// Context menu state
	const [ctx, setCtx] = useState<{ visible: boolean; x: number; y: number; items: MenuItem[] }>({
		visible: false,
		x: 0,
		y: 0,
		items: [],
	});

	const [collapsedProjects, setCollapsedProjects] = useState<Set<string>>(loadCollapsed);

	// Search + state filter
	const [searchQuery, setSearchQuery] = useState('');
	const [stateFilter, setStateFilter] = useState('all');

	const loadProjects = useCallback(async () => {
		setLoading(true);
		setError(null);
		try {
			setProjects(await api.projects.list());
		} catch (e) {
			setError(errMsg(e));
		} finally {
			setLoading(false);
		}
	}, []);

	// Project cards are page state. Refetch without the loading placeholder.
	useLiveUpdates(['jobs', 'uploads'], () => {
		api.projects.list().then(setProjects).catch(() => {});
	});

	const upload = useClipUpload(projects, loadProjects);
	const { uploading, uploadProgress, uploadError, setUploadError, handleFiles } = upload;

	const reloadAll = useCallback(() => Promise.all([loadProjects(), refreshClips()]), [loadProjects]);

	function toggleSelect(clipPath: string) {
		setSelectedClips((prev) => {
			const next = new Set(prev);
			if (next.has(clipPath)) next.delete(clipPath);
			else next.add(clipPath);
			return next;
		});
	}

	function clearSelection() {
		setSelectedClips(new Set());
	}

	function openMenu(e: MouseEvent, items: MenuItem[]) {
		e.preventDefault();
		// Keyboard invocation (Shift+F10 / Menu key) reports clientX/Y of 0,0;
		// anchor the menu to the invoking element instead.
		const keyboard = e.clientX === 0 && e.clientY === 0;
		const rect = (e.currentTarget as HTMLElement | null)?.getBoundingClientRect();
		setCtx({
			visible: true,
			x: keyboard && rect ? rect.left : e.clientX,
			y: keyboard && rect ? rect.bottom + 4 : e.clientY,
			items,
		});
	}

	async function moveClip(clipName: string, project: string, folder?: string, from?: ClipSource) {
		await api.clips.move(clipName, project, folder, from);
		await reloadAll();
	}

	async function deleteProject(name: string, displayName: string) {
		if (!confirm(`Delete project "${displayName}" and ALL clips inside it? This cannot be undone.`)) return;
		try {
			await api.projects.delete(name);
			await reloadAll();
		} catch (e) {
			toast.error(errMsg(e));
		}
	}

	function reportStarted(batch: JobBatch, started: string) {
		const partial = leftOutMessage(batch);
		if (partial) toast.warning(partial, 8000);
		else toast.success(started);
	}

	function showSelectionContext(e: MouseEvent) {
		const clips = selected;
		const names = [...new Set(clips.map((c) => c.name))];
		const run = (label: string, fn: () => Promise<JobBatch>): MenuItem['action'] => async () => {
			try {
				reportStarted(await fn(), `${label} started for ${names.length} clips`);
				await refreshJobs();
				clearSelection();
			} catch (err) {
				toast.error(errMsg(err));
			}
		};
		openMenu(e, [
			{
				label: `Run Pipeline (${names.length} clips)`,
				action: run('Pipeline', () => api.jobs.submitPipeline(names)),
			},
			{
				label: `Run Inference (${names.length} clips)`,
				action: run('Inference', () => {
					const params = useDefaultParams.getState();
					const outputConfig = useDefaultOutputConfig.getState();
					return api.jobs.submitInference(names, params, outputConfig);
				}),
			},
			SEPARATOR,
			{
				label: `Delete Selected (${clips.length})`,
				danger: true,
				action: async () => {
					if (!confirm(`Delete ${clips.length} selected clips? This cannot be undone.`)) return;
					for (const clip of clips) {
						try {
							await api.clips.delete(clip.name, clip);
						} catch (err) {
							toast.error(errMsg(err));
						}
					}
					clearSelection();
					await loadProjects();
				},
			},
			SEPARATOR,
			{ label: 'Clear selection', action: clearSelection },
		]);
	}

	function showProjectContext(e: MouseEvent, project: Project) {
		const clipNames = project.clips.map((c) => c.name);
		const everyClip = projectClips(project);
		openMenu(e, [
			{
				label: `Process All (${project.clip_count} clips)`,
				disabled: project.clip_count === 0,
				action: async () => {
					try {
						const batch = await api.jobs.submitPipeline(clipNames);
						reportStarted(batch, `Pipeline started for ${clipNames.length} clips`);
						await refreshJobs();
					} catch (err) {
						toast.error(errMsg(err));
					}
				},
			},
			SEPARATOR,
			{
				label: 'Rename',
				action: async () => {
					const name = prompt('New project name:', project.display_name);
					if (name && name.trim()) {
						await api.projects.rename(project.name, name.trim());
						await loadProjects();
					}
				},
			},
			SEPARATOR,
			{
				label: `Delete All Clips (${everyClip.length})`,
				danger: true,
				disabled: everyClip.length === 0,
				action: async () => {
					if (!confirm(`Delete all ${everyClip.length} clips in "${project.display_name}"? This cannot be undone.`)) return;
					for (const clip of everyClip) {
						try {
							await api.clips.delete(clip.name, clip);
						} catch (err) {
							toast.error(errMsg(err));
						}
					}
					await loadProjects();
				},
			},
			{
				label: 'Delete project',
				danger: true,
				action: () => deleteProject(project.name, project.display_name),
			},
		]);
	}

	function showClipContext(e: MouseEvent, clip: Clip, project: Project) {
		const otherProjects = projects.filter((p) => p.name !== project.name);

		// Move to other projects
		const moveProjectItems: MenuItem[] = otherProjects.map((p) => ({
			label: `📁 ${p.display_name}`,
			action: () => moveClip(clip.name, p.name, undefined, clip).catch((err) => toast.error(errMsg(err))),
		}));

		// Move to folders within current project
		const moveFolderItems: MenuItem[] = [];

		// "Move to loose clips" option (if clip is in a folder)
		if (clip.folder_name) {
			moveFolderItems.push({
				label: '↑ Loose clips (no folder)',
				action: () => moveClip(clip.name, project.name, undefined, clip).catch((err) => toast.error(errMsg(err))),
			});
		}

		// Move to existing folders in this project
		for (const f of project.folders || []) {
			if (f.name === clip.folder_name) continue; // skip current folder
			moveFolderItems.push({
				label: `📂 ${f.display_name}`,
				action: () => moveClip(clip.name, project.name, f.name, clip).catch((err) => toast.error(errMsg(err))),
			});
		}

		// Create new folder and move
		moveFolderItems.push({
			label: '+ New folder...',
			action: async () => {
				const name = prompt('Folder name:');
				if (!name?.trim()) return;
				try {
					const folder = await api.projects.createFolder(project.name, name.trim());
					await moveClip(clip.name, project.name, folder.name, clip);
				} catch (err) {
					toast.error(errMsg(err));
				}
			},
		});

		const allMoveItems: MenuItem[] = [];
		if (moveFolderItems.length > 0) {
			allMoveItems.push({ label: 'Move to folder', header: true });
			allMoveItems.push(...moveFolderItems);
		}
		if (moveProjectItems.length > 0) {
			allMoveItems.push({ label: 'Move to project', header: true });
			allMoveItems.push(...moveProjectItems);
		}

		openMenu(e, [
			{
				label: 'Open',
				action: () => router.push(`/clips/${encodeURIComponent(clip.name)}`),
			},
			{
				label: 'Run full pipeline',
				disabled: clip.state === 'COMPLETE',
				action: async () => {
					try {
						await api.jobs.submitPipeline([clip.name]);
						await refreshJobs();
					} catch (err) {
						toast.error(errMsg(err));
					}
				},
			},
			SEPARATOR,
			...(allMoveItems.length > 0 ? [...allMoveItems, SEPARATOR] : []),
			{
				label: 'Delete clip',
				danger: true,
				action: async () => {
					if (confirm(`Delete clip "${clip.name}"?`)) {
						try {
							await api.clips.delete(clip.name, clip);
						} catch (err) {
							toast.error(errMsg(err));
						}
						await loadProjects();
					}
				},
			},
		]);
	}

	const filteredProjects = useMemo(() => {
		if (!searchQuery && stateFilter === 'all') return projects;
		const q = searchQuery.toLowerCase();
		return projects
			.map((p) => {
				const filteredClips = p.clips.filter((c) => matchClip(c, q, p.display_name, stateFilter));
				const filteredFolders = (p.folders || [])
					.map((f) => ({ ...f, clips: f.clips.filter((c) => matchClip(c, q, p.display_name, stateFilter)) }))
					.filter((f) => f.clips.length > 0);
				const totalClips = filteredClips.length + filteredFolders.reduce((s, f) => s + f.clips.length, 0);
				return { ...p, clips: filteredClips, folders: filteredFolders, clip_count: totalClips };
			})
			.filter((p) => p.clip_count > 0 || (!q && stateFilter === 'all'));
	}, [projects, searchQuery, stateFilter]);

	async function createProject() {
		if (!newProjectName.trim()) return;
		setCreatingProject(true);
		try {
			await api.projects.create(newProjectName.trim());
			setNewProjectName('');
			setShowCreateForm(false);
			await loadProjects();
		} catch (e) {
			setUploadError(errMsg(e));
		} finally {
			setCreatingProject(false);
		}
	}

	function toggleProject(name: string) {
		const next = new Set(collapsedProjects);
		if (next.has(name)) next.delete(name);
		else next.add(name);
		setCollapsedProjects(next);
		saveCollapsed(next);
	}

	// Dropping an existing clip onto a project (header or clip area) moves it there.
	async function dropClipOnProject(e: DragEvent, project: Project): Promise<boolean> {
		const clipName = e.dataTransfer?.getData('text/clip-name');
		if (!clipName) return false;
		const source = e.dataTransfer?.getData('text/clip-source');
		try {
			await moveClip(clipName, project.name, undefined, source ? JSON.parse(source) : undefined);
		} catch (err) {
			toast.error(errMsg(err));
		}
		return true;
	}

	function onDrop(e: DragEvent) {
		e.preventDefault();
		setDragOver(false);
		if (e.dataTransfer?.files.length) handleFiles(e.dataTransfer.files);
	}

	function onFileInput(e: ChangeEvent<HTMLInputElement>) {
		const input = e.target;
		if (input.files?.length) {
			handleFiles(input.files);
			input.value = '';
		}
	}

	function onCreateKeydown(e: KeyboardEvent<HTMLInputElement>) {
		if (e.key === 'Enter') createProject();
		if (e.key === 'Escape') setShowCreateForm(false);
	}

	const totalClips = projects.reduce((sum, p) => sum + p.clips.length, 0);

	// Initial load
	useEffect(() => {
		loadProjects();
	}, [loadProjects]);

	// Reload when active org changes (org switcher)
	const prevOrg = useRef(activeOrgId);
	useEffect(() => {
		if (activeOrgId && activeOrgId !== prevOrg.current) {
			prevOrg.current = activeOrgId;
			loadProjects();
		}
	}, [activeOrgId, loadProjects]);

	// Reload projects when global clips store changes (WS clip:state_changed)
	const prevClipCount = useRef(allClips.length);
	useEffect(() => {
		// Detect state changes by comparing against what this page last loaded
		const prev = projects.flatMap((p) => p.clips);
		const changed =
			allClips.length !== prevClipCount.current ||
			allClips.some((c) => {
				const match = prev.find((p) => p.name === c.name);
				return match && match.state !== c.state;
			});
		if (changed && !loading) {
			prevClipCount.current = allClips.length;
			loadProjects();
		}
	}, [allClips, projects, loading, loadProjects]);

	function renderClip(clip: Clip, project: Project, withMoveSelect: boolean) {
		return (
			<div
				key={clip.name}
				className={cx(styles['clip-wrap'], selectedClips.has(clip.root_path) && styles.selected)}
				draggable
				onDragStart={(e) => {
					e.dataTransfer.setData('text/clip-name', clip.name);
					e.dataTransfer.setData('text/clip-source', JSON.stringify(clip));
					setDraggingClip(true);
				}}
				onDragEnd={() => {
					setDraggingClip(false);
					setDropTargetProject(null);
				}}
				onContextMenu={(e) => (hasSelection ? showSelectionContext(e) : showClipContext(e, clip, project))}
			>
				<label className={styles['clip-checkbox']}>
					<input
						type="checkbox"
						checked={selectedClips.has(clip.root_path)}
						onChange={() => toggleSelect(clip.root_path)}
						onClick={(e) => e.stopPropagation()}
						aria-label={`Select ${clip.name}`}
					/>
				</label>
				<ClipCard clip={clip} />
				{withMoveSelect && projects.length > 1 && (
					<select
						className={styles['move-select']}
						value=""
						onChange={async (e) => {
							const target = e.target.value;
							if (!target) return;
							try {
								await moveClip(clip.name, target, undefined, clip);
							} catch (err) {
								toast.error(errMsg(err));
							}
						}}
					>
						<option value="" disabled>Move to...</option>
						{projects
							.filter((p) => p.name !== project.name)
							.map((other) => (
								<option key={other.name} value={other.name}>{other.display_name}</option>
							))}
					</select>
				)}
			</div>
		);
	}

	return (
		<>
			<div
				className={cx(styles.page, dragOver && styles['drag-over'])}
				onDrop={onDrop}
				onDragOver={(e) => {
					e.preventDefault();
					setDragOver(true);
				}}
				onDragLeave={() => setDragOver(false)}
			>
				<div className={styles['page-header']}>
					<div className={styles['header-left']}>
						<h1 className={styles['page-title']}>Projects</h1>
						{!loading && (
							<span className={styles['header-count']}>
								{projects.length} {projects.length === 1 ? 'project' : 'projects'} &middot; {totalClips} {totalClips === 1 ? 'clip' : 'clips'}
							</span>
						)}
					</div>
					<div className={styles['header-actions']}>
						<button type="button" className={styles['btn-ghost']} onClick={() => setShowCreateForm((v) => !v)} title="New project">
							<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M7 2v10M2 7h10" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>
							New project
						</button>
						<label className={cx(styles['btn-accent'], uploading && styles.disabled)} data-tour="clips-upload">
							<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M7 2v8M3 6l4-4 4 4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /><path d="M2 11h10" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>
							{uploading ? `Uploading ${uploadProgress}%` : 'Upload'}
							<input
								type="file"
								accept={UPLOAD_ACCEPT}
								multiple
								hidden
								onChange={onFileInput}
								disabled={uploading}
							/>
						</label>
						<button type="button" className={styles['btn-ghost']} onClick={loadProjects} disabled={loading} aria-label="Refresh clips">
							<svg width="14" height="14" viewBox="0 0 14 14" fill="none" className={loading ? styles.spinning : undefined}><path d="M12 7a5 5 0 11-1.5-3.5M12 2v3h-3" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" /></svg>
						</button>
					</div>
				</div>

				{showCreateForm && (
					<div className={styles['create-form']}>
						<input
							type="text"
							className={styles['create-input']}
							placeholder="Project name..."
							value={newProjectName}
							onChange={(e) => setNewProjectName(e.target.value)}
							onKeyDown={onCreateKeydown}
							disabled={creatingProject}
						/>
						<button type="button" className={styles['btn-sm']} onClick={createProject} disabled={creatingProject || !newProjectName.trim()}>
							{creatingProject ? 'Creating...' : 'Create'}
						</button>
						<button type="button" className={styles['btn-ghost-sm']} onClick={() => setShowCreateForm(false)}>Cancel</button>
					</div>
				)}

				{/* Search + state filter */}
				<div className={styles['filter-bar']}>
					<input
						type="text"
						className={styles['filter-search']}
						placeholder="Search clips or projects..."
						value={searchQuery}
						onChange={(e) => setSearchQuery(e.target.value)}
					/>
					<div className={styles['state-toggles']}>
						<button type="button" className={cx(styles['state-btn'], stateFilter === 'all' && styles.active)} onClick={() => setStateFilter('all')}>All</button>
						{STATES.map((s) => (
							<button
								key={s}
								type="button"
								className={cx(styles['state-btn'], stateFilter === s && styles.active)}
								data-state={s}
								onClick={() => setStateFilter(stateFilter === s ? 'all' : s)}
							>
								{stateLabel(s)}
							</button>
						))}
					</div>
				</div>

				{hasSelection && (
					<div className={styles['selection-bar']}>
						<span className={styles['selection-count']}>
							{selected.length} clip{selected.length !== 1 ? 's' : ''} selected
						</span>
						<button type="button" className={styles['btn-ghost-sm']} onClick={(e) => showSelectionContext(e)}>Actions</button>
						<button type="button" className={styles['btn-ghost-sm']} onClick={clearSelection}>Clear</button>
					</div>
				)}

				{(uploadError || (error && projects.length > 0)) && (
					<div className={styles['error-banner']} role="alert">
						{uploadError || error}
					</div>
				)}

				{uploading && (
					<div className={styles['upload-bar']}>
						<div className={styles['upload-bar-fill']} style={{ width: `${uploadProgress}%` }} />
						<span className={styles['upload-bar-text']}>Uploading {uploadProgress}%</span>
					</div>
				)}

				{dragOver && (
					<div className={styles['drop-overlay']}>
						<div className={styles['drop-content']}>
							<svg width="36" height="36" viewBox="0 0 36 36" fill="none"><path d="M18 6v18M10 14l8-8 8 8" stroke="var(--accent)" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" /><path d="M5 28h26" stroke="var(--accent)" strokeWidth="2.5" strokeLinecap="round" /></svg>
							<span className={styles['drop-text']}>Drop videos or zipped frames</span>
							{retentionPolicyHint && (
								<span className={styles['retention-hint']}>{retentionPolicyHint}</span>
							)}
						</div>
					</div>
				)}

				{loading ? (
					<LoadingState label="Loading clips" />
				) : error && projects.length === 0 ? (
					<LoadError title="Could not load clips" message={error} onRetry={reloadAll} />
				) : filteredProjects.length === 0 ? (
					<div className={styles['empty-state']}>
						{searchQuery || stateFilter !== 'all' ? (
							<>
								<p className={styles['empty-text']}>No clips match your filters</p>
								<button
									type="button"
									className={styles['btn-ghost-sm']}
									onClick={() => {
										setSearchQuery('');
										setStateFilter('all');
									}}
								>
									Clear filters
								</button>
							</>
						) : (
							<>
								<svg width="48" height="48" viewBox="0 0 48 48" fill="none">
									<rect x="6" y="10" width="36" height="28" rx="4" stroke="var(--text-tertiary)" strokeWidth="1.5" />
									<path d="M14 10v28M34 10v28M6 19h8M34 19h8M6 29h8M34 29h8" stroke="var(--text-tertiary)" strokeWidth="1.2" />
								</svg>
								<p className={styles['empty-text']}>No projects yet</p>
								<p className={styles['empty-hint']}>Drag &amp; drop video files here, or click Upload to get started.</p>
								{retentionPolicyHint && (
									<p className={styles['retention-hint']}>{retentionPolicyHint}</p>
								)}
							</>
						)}
					</div>
				) : (
					<div className={styles['project-list']}>
						{filteredProjects.map((project) => {
							const collapsed = collapsedProjects.has(project.name);
							return (
								<div key={project.name} className={styles['project-group']}>
									<div
										className={cx(styles['project-header'], draggingClip && dropTargetProject === project.name && styles['drop-highlight'])}
										role="button"
										tabIndex={0}
										aria-expanded={!collapsed}
										onClick={() => toggleProject(project.name)}
										onKeyDown={(e) => {
											if (e.key === 'Enter' || e.key === ' ') {
												e.preventDefault();
												toggleProject(project.name);
											}
										}}
										onContextMenu={(e) => showProjectContext(e, project)}
										onDragOver={(e) => {
											e.preventDefault();
											setDropTargetProject(project.name);
										}}
										onDragLeave={() => {
											if (dropTargetProject === project.name) setDropTargetProject(null);
										}}
										onDrop={async (e) => {
											e.preventDefault();
											setDropTargetProject(null);
											setDraggingClip(false);
											await dropClipOnProject(e, project);
										}}
									>
										<svg className={cx(styles.chevron, collapsed && styles.collapsed)} width="12" height="12" viewBox="0 0 12 12" fill="none">
											<path d="M3 4.5l3 3 3-3" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" />
										</svg>
										<span className={styles['project-name']}>{project.display_name}</span>
										<span className={styles['project-count']}>
											{project.clip_count} clip{project.clip_count !== 1 ? 's' : ''}
										</span>
										{project.created && (
											<span className={styles['project-date']}>{new Date(project.created).toLocaleDateString()}</span>
										)}
										<button
											type="button"
											className={styles['project-delete']}
											title="Delete project"
											onClick={(e) => {
												e.stopPropagation();
												deleteProject(project.name, project.display_name);
											}}
										>
											<svg width="12" height="12" viewBox="0 0 12 12" fill="none"><path d="M3 3l6 6M9 3l-6 6" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" /></svg>
										</button>
									</div>
									{!collapsed && (
										<div
											className={cx(styles['project-clips'], dropTargetClips === project.name && styles['drop-target'])}
											onDragOver={(e) => {
												e.preventDefault();
												setDropTargetClips(project.name);
											}}
											onDragLeave={() => setDropTargetClips(null)}
											onDrop={async (e) => {
												e.preventDefault();
												setDropTargetClips(null);
												// Handle clip move (dragging an existing clip between projects).
												// File drops bubble up to the page-level handler, which opens the upload dialog.
												await dropClipOnProject(e, project);
											}}
										>
											{/* Folders inside project */}
											{project.folders?.map((folder) => {
												const folderKey = `${project.name}:${folder.name}`;
												const folderCollapsed = collapsedProjects.has(folderKey);
												return (
													<div key={folder.name} className={styles['folder-group']}>
														<div className={styles['folder-header']} role="button" tabIndex={0} onClick={() => toggleProject(folderKey)}>
															<svg className={cx(styles.chevron, folderCollapsed && styles.collapsed)} width="10" height="10" viewBox="0 0 12 12" fill="none">
																<path d="M3 4.5l3 3 3-3" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" />
															</svg>
															<svg width="14" height="14" viewBox="0 0 16 16" fill="none" style={{ color: 'var(--secondary)' }}>
																<path d="M2 4h5l2 2h5v7H2V4z" stroke="currentColor" strokeWidth="1.2" fill="none" />
															</svg>
															<span className={styles['folder-name']}>{folder.display_name}</span>
															<span className={styles['folder-count']}>{folder.clips.length}</span>
														</div>
														{!folderCollapsed && (
															<div className={cx(styles['clip-grid'], styles['folder-clips'])}>
																{folder.clips.map((clip) => renderClip(clip, project, false))}
															</div>
														)}
													</div>
												);
											})}
											{/* Loose clips (no folder) */}
											{project.clips.length === 0 && (!project.folders || project.folders.length === 0) && (
												<p className={styles['no-clips']}>Drop clips here or upload new ones</p>
											)}
											{project.clips.length > 0 && (
												<div className={styles['clip-grid']}>
													{project.clips.map((clip) => renderClip(clip, project, true))}
												</div>
											)}
										</div>
									)}
								</div>
							);
						})}
					</div>
				)}
			</div>

			<ContextMenu
				visible={ctx.visible}
				onVisibleChange={(visible) => setCtx((c) => ({ ...c, visible }))}
				x={ctx.x}
				y={ctx.y}
				items={ctx.items}
			/>

			<UploadModal upload={upload} projects={projects} retentionHint={retentionPolicyHint} />
		</>
	);
}
