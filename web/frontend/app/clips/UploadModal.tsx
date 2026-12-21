'use client';

import type { Project } from '@/lib/api';
import type { ClipUpload } from './useClipUpload';
import styles from './page.module.css';

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

export default function UploadModal({ upload, projects }: { upload: ClipUpload; projects: Project[] }) {
	const u = upload;
	if (!u.showUploadModal) return null;

	const selectedProject = projects.find((p) => p.name === u.uploadSelectedProject);
	const close = () => u.setShowUploadModal(false);

	return (
		<div
			className={styles['modal-overlay']}
			onClick={() => {
				if (u.uploadStatus === 'done' || u.uploadStatus === 'choose') close();
			}}
		>
			<div className={styles.modal} onClick={(e) => e.stopPropagation()}>
				{u.uploadStatus === 'choose' ? (
					<>
						<h2 className={styles['modal-title']}>
							Upload {u.pendingFiles.length} file{u.pendingFiles.length !== 1 ? 's' : ''}
						</h2>
						<div className={styles['project-choice']}>
							{projects.length > 0 && (
								<div className={styles['choice-tabs']}>
									<button type="button" className={cx(styles['choice-tab'], 'mono', u.uploadProjectMode === 'existing' && styles.active)} onClick={() => u.setUploadProjectMode('existing')}>Existing Project</button>
									<button type="button" className={cx(styles['choice-tab'], 'mono', u.uploadProjectMode === 'new' && styles.active)} onClick={() => u.setUploadProjectMode('new')}>New Project</button>
								</div>
							)}
							{u.uploadProjectMode === 'existing' && projects.length > 0 ? (
								<select className={cx(styles['modal-select'], 'mono')} value={u.uploadSelectedProject} onChange={(e) => u.setUploadSelectedProject(e.target.value)}>
									{projects.map((p) => (
										<option key={p.name} value={p.name}>{p.display_name} ({p.clip_count} clips)</option>
									))}
								</select>
							) : (
								<label className={styles['modal-field']}>
									<span className={cx(styles['field-label'], 'mono')}>PROJECT NAME</span>
									<input type="text" className={cx(styles['modal-input'], 'mono')} value={u.uploadProjectName} onChange={(e) => u.setUploadProjectName(e.target.value)} placeholder="e.g. Workshop Day 1" />
								</label>
							)}
						</div>
						{u.uploadProjectMode === 'existing' && u.uploadSelectedProject && (
							<div className={styles['folder-choice']}>
								<span className={cx(styles['field-label'], 'mono')}>FOLDER (optional)</span>
								<div className={styles['choice-tabs']}>
									<button type="button" className={cx(styles['choice-tab'], 'mono', u.uploadFolderMode === 'none' && styles.active)} onClick={() => u.setUploadFolderMode('none')}>None</button>
									{!!selectedProject?.folders?.length && (
										<button
											type="button"
											className={cx(styles['choice-tab'], 'mono', u.uploadFolderMode === 'existing' && styles.active)}
											onClick={() => {
												u.setUploadFolderMode('existing');
												const f = selectedProject.folders[0];
												if (f) u.setUploadSelectedFolder(f.name);
											}}
										>
											Existing
										</button>
									)}
									<button type="button" className={cx(styles['choice-tab'], 'mono', u.uploadFolderMode === 'new' && styles.active)} onClick={() => u.setUploadFolderMode('new')}>New</button>
								</div>
								{u.uploadFolderMode === 'existing' ? (
									<select className={cx(styles['modal-select'], 'mono')} value={u.uploadSelectedFolder} onChange={(e) => u.setUploadSelectedFolder(e.target.value)}>
										{(selectedProject?.folders ?? []).map((f) => (
											<option key={f.name} value={f.name}>{f.display_name} ({f.clips.length})</option>
										))}
									</select>
								) : u.uploadFolderMode === 'new' ? (
									<input type="text" className={cx(styles['modal-input'], 'mono')} value={u.uploadNewFolderName} onChange={(e) => u.setUploadNewFolderName(e.target.value)} placeholder="e.g. Scene 1" />
								) : null}
							</div>
						)}
						<div className={cx(styles['modal-files'], 'mono')}>
							{u.pendingFiles.map((f, i) => (
								<span key={`${f.name}-${i}`} className={styles['file-name']}>{f.name}</span>
							))}
						</div>
						<div className={styles['modal-actions']}>
							<button type="button" className={cx(styles['btn-primary'], 'mono')} onClick={u.startUpload}>Upload</button>
							<button type="button" className={cx(styles['btn-secondary'], 'mono')} onClick={close}>Cancel</button>
						</div>
					</>
				) : u.uploadStatus === 'uploading' ? (
					<>
						<h2 className={styles['modal-title']}>Uploading...</h2>
						<div className={styles['modal-progress-list']}>
							{u.uploadFileProgress.map((fp, i) => (
								<div key={`${fp.name}-${i}`} className={styles['progress-item']}>
									<span className={cx(styles['file-name'], 'mono')}>{fp.name}</span>
									<div className={styles['progress-bar-sm']}>
										<div className={styles['progress-fill-sm']} style={{ width: `${fp.progress}%` }} />
									</div>
									<span className={cx(styles['progress-pct'], 'mono')}>{fp.done ? '✓' : `${fp.progress}%`}</span>
								</div>
							))}
						</div>
					</>
				) : u.uploadStatus === 'extracting' ? (
					<>
						<h2 className={styles['modal-title']}>Extracting frames...</h2>
						<p className={cx(styles['modal-hint'], 'mono')}>Extraction jobs have been queued. You can close this and check progress on the Jobs page.</p>
						<button type="button" className={cx(styles['btn-secondary'], 'mono')} onClick={close}>Close</button>
					</>
				) : (
					<>
						<h2 className={styles['modal-title']}>Upload complete</h2>
						<button type="button" className={cx(styles['btn-primary'], 'mono')} onClick={close}>Done</button>
					</>
				)}
				{u.uploadError && <div className={cx(styles['modal-error'], 'mono')}>{u.uploadError}</div>}
			</div>
		</div>
	);
}
