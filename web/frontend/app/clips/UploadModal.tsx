'use client';

import { useId, useRef } from 'react';
import type { Project } from '@/lib/api';
import { useDialogFocus } from '@/lib/useDialogFocus';
import { FRAME_FORMATS_HINT } from './uploadFormats';
import type { ClipUpload } from './useClipUpload';
import styles from './page.module.css';

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

export default function UploadModal({
	upload,
	projects,
	retentionHint = null,
}: {
	upload: ClipUpload;
	projects: Project[];
	retentionHint?: string | null;
}) {
	const u = upload;
	const dialogRef = useRef<HTMLDivElement | null>(null);
	const titleId = useId();
	const uploading = u.uploadStatus === 'uploading';
	const close = () => u.setShowUploadModal(false);

	useDialogFocus(dialogRef, {
		open: u.showUploadModal,
		onEscape: () => {
			if (!uploading) close();
		},
		initialFocus: u.uploadStatus === 'choose' ? undefined : dialogRef,
	});

	if (!u.showUploadModal) return null;

	const selectedProject = projects.find((p) => p.name === u.uploadSelectedProject);
	const doneCount = u.uploadFileProgress.filter((fp) => fp.done).length;
	const totalCount = u.uploadFileProgress.length;

	return (
		<div
			className={styles['modal-overlay']}
			onClick={() => {
				if (!uploading) close();
			}}
		>
			<div
				ref={dialogRef}
				className={styles.modal}
				role="dialog"
				aria-modal="true"
				aria-labelledby={titleId}
				tabIndex={-1}
				onClick={(e) => e.stopPropagation()}
			>
				{u.uploadStatus === 'choose' ? (
					<>
						<h2 id={titleId} className={styles['modal-title']}>
							Upload {u.pendingFiles.length} file{u.pendingFiles.length !== 1 ? 's' : ''}
						</h2>
						<div className={styles['project-choice']}>
							{projects.length > 0 && (
								<div className={styles['choice-tabs']}>
									<button
										type="button"
										className={cx(styles['choice-tab'], u.uploadProjectMode === 'existing' && styles.active)}
										aria-pressed={u.uploadProjectMode === 'existing'}
										onClick={() => u.setUploadProjectMode('existing')}
									>
										Existing Project
									</button>
									<button
										type="button"
										className={cx(styles['choice-tab'], u.uploadProjectMode === 'new' && styles.active)}
										aria-pressed={u.uploadProjectMode === 'new'}
										onClick={() => u.setUploadProjectMode('new')}
									>
										New Project
									</button>
								</div>
							)}
							{u.uploadProjectMode === 'existing' && projects.length > 0 ? (
								<select
									className={styles['modal-select']}
									aria-label="Project"
									value={u.uploadSelectedProject}
									onChange={(e) => u.setUploadSelectedProject(e.target.value)}
								>
									{projects.map((p) => (
										<option key={p.name} value={p.name}>
											{p.display_name} ({p.clip_count} clips)
										</option>
									))}
								</select>
							) : (
								<label className={styles['modal-field']}>
									<span className={styles['field-label']}>Project name</span>
									<input
										type="text"
										className={styles['modal-input']}
										aria-label="Project"
										value={u.uploadProjectName}
										onChange={(e) => u.setUploadProjectName(e.target.value)}
										placeholder="e.g. Workshop Day 1"
									/>
								</label>
							)}
						</div>
						{u.uploadProjectMode === 'existing' && u.uploadSelectedProject && (
							<div className={styles['folder-choice']}>
								<span className={styles['field-label']}>Folder (optional)</span>
								<div className={styles['choice-tabs']}>
									<button
										type="button"
										className={cx(styles['choice-tab'], u.uploadFolderMode === 'none' && styles.active)}
										aria-pressed={u.uploadFolderMode === 'none'}
										onClick={() => u.setUploadFolderMode('none')}
									>
										None
									</button>
									{!!selectedProject?.folders?.length && (
										<button
											type="button"
											className={cx(styles['choice-tab'], u.uploadFolderMode === 'existing' && styles.active)}
											aria-pressed={u.uploadFolderMode === 'existing'}
											onClick={() => {
												u.setUploadFolderMode('existing');
												const f = selectedProject.folders[0];
												if (f) u.setUploadSelectedFolder(f.name);
											}}
										>
											Existing
										</button>
									)}
									<button
										type="button"
										className={cx(styles['choice-tab'], u.uploadFolderMode === 'new' && styles.active)}
										aria-pressed={u.uploadFolderMode === 'new'}
										onClick={() => u.setUploadFolderMode('new')}
									>
										New
									</button>
								</div>
								{u.uploadFolderMode === 'existing' ? (
									<select
										className={styles['modal-select']}
										aria-label="Folder"
										value={u.uploadSelectedFolder}
										onChange={(e) => u.setUploadSelectedFolder(e.target.value)}
									>
										{(selectedProject?.folders ?? []).map((f) => (
											<option key={f.name} value={f.name}>
												{f.display_name} ({f.clips.length})
											</option>
										))}
									</select>
								) : u.uploadFolderMode === 'new' ? (
									<input
										type="text"
										className={styles['modal-input']}
										aria-label="New folder name"
										value={u.uploadNewFolderName}
										onChange={(e) => u.setUploadNewFolderName(e.target.value)}
										placeholder="e.g. Scene 1"
									/>
								) : null}
							</div>
						)}
						<div className={styles['modal-files']}>
							{u.pendingFiles.map((f, i) => (
								<span key={`${f.name}-${i}`} className={styles['file-name']}>
									{f.name}
								</span>
							))}
						</div>
						{retentionHint && (
							<p className={styles['retention-hint']}>{retentionHint}</p>
						)}
						<p className={styles['modal-hint']}>{FRAME_FORMATS_HINT}</p>
						<div className={styles['modal-actions']}>
							<button type="button" className={styles['btn-primary']} onClick={u.startUpload}>
								Upload
							</button>
							<button type="button" className={styles['btn-secondary']} onClick={close}>
								Cancel
							</button>
						</div>
					</>
				) : u.uploadStatus === 'uploading' ? (
					<>
						<h2 id={titleId} className={styles['modal-title']}>
							Uploading...
						</h2>
						{totalCount > 0 && (
							<div className={styles['modal-hint']} role="status" aria-live="polite">
								Uploading {doneCount} of {totalCount} files
							</div>
						)}
						<div className={styles['modal-progress-list']}>
							{u.uploadFileProgress.map((fp, i) => (
								<div key={`${fp.name}-${i}`} className={styles['progress-item']}>
									<span className={styles['file-name']}>{fp.name}</span>
									<div className={styles['progress-bar-sm']}>
										<div className={styles['progress-fill-sm']} style={{ width: `${fp.progress}%` }} />
									</div>
									<span className={styles['progress-pct']}>
										{fp.done ? '✓' : `${fp.progress}%`}
									</span>
								</div>
							))}
						</div>
					</>
				) : u.uploadStatus === 'extracting' ? (
					<>
						<h2 id={titleId} className={styles['modal-title']}>
							Extracting frames...
						</h2>
						<p className={styles['modal-hint']}>
							Extraction jobs have been queued. You can close this and check progress on the Jobs page.
						</p>
						<button type="button" className={styles['btn-secondary']} onClick={close}>
							Close
						</button>
					</>
				) : (
					<>
						<h2 id={titleId} className={styles['modal-title']}>
							Upload complete
						</h2>
						<button type="button" className={styles['btn-primary']} onClick={close}>
							Done
						</button>
					</>
				)}
				{u.uploadError && (
					<div className={styles['modal-error']} role="alert">
						{u.uploadError}
					</div>
				)}
			</div>
		</div>
	);
}