'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { api } from '@/lib/api';
import type { Project } from '@/lib/api';
import { refreshClips } from '@/lib/stores/clips';
import { refreshJobs } from '@/lib/stores/jobs';
import { useAutoExtractFrames } from '@/lib/stores/settings';

const VIDEO_EXTS = ['.mp4', '.mov', '.avi', '.mkv', '.mxf', '.webm', '.m4v'];
const IMAGE_EXTS = ['.png', '.jpg', '.jpeg', '.exr', '.tif', '.tiff', '.bmp', '.dpx'];
const isVideo = (name: string) => VIDEO_EXTS.some((ext) => name.toLowerCase().endsWith(ext));
const isImage = (name: string) => IMAGE_EXTS.some((ext) => name.toLowerCase().endsWith(ext));
const isZip = (name: string) => name.toLowerCase().endsWith('.zip');

export type UploadStatus = 'choose' | 'uploading' | 'extracting' | 'done';
export type FileProgress = { name: string; progress: number; done: boolean };

function errMsg(e: unknown): string {
	return e instanceof Error ? e.message : String(e);
}

/** Upload flow for the clips page: file validation, the project/folder chooser state and the upload itself. */
export function useClipUpload(projects: Project[], loadProjects: () => Promise<void>) {
	const router = useRouter();

	const [uploading, setUploading] = useState(false);
	// Mirrors the original, where the percentage was displayed but never updated.
	const uploadProgress = 0;
	const [uploadError, setUploadError] = useState<string | null>(null);
	const [showUploadModal, setShowUploadModal] = useState(false);
	const [pendingFiles, setPendingFiles] = useState<File[]>([]);
	const [uploadProjectName, setUploadProjectName] = useState('');
	const [uploadProjectMode, setUploadProjectMode] = useState<'new' | 'existing'>('new');
	const [uploadSelectedProject, setUploadSelectedProject] = useState('');
	const [uploadFolderMode, setUploadFolderMode] = useState<'none' | 'existing' | 'new'>('none');
	const [uploadSelectedFolder, setUploadSelectedFolder] = useState('');
	const [uploadNewFolderName, setUploadNewFolderName] = useState('');
	const [uploadStatus, setUploadStatus] = useState<UploadStatus>('choose');
	const [uploadFileProgress, setUploadFileProgress] = useState<FileProgress[]>([]);

	function patchProgress(idx: number, patch: Partial<FileProgress>) {
		if (idx < 0) return;
		setUploadFileProgress((prev) => prev.map((p, i) => (i === idx ? { ...p, ...patch } : p)));
	}

	function handleFiles(files: FileList | File[]) {
		const valid = Array.from(files).filter((f) => isVideo(f.name) || isImage(f.name) || isZip(f.name));
		if (valid.length === 0) {
			setUploadError('No supported files. Use videos, images, or zipped frames.');
			return;
		}
		setPendingFiles(valid);
		// Default project name from first file
		setUploadProjectName(valid[0].name.replace(/\.[^.]+$/, '').replace(/[_-]/g, ' '));
		setUploadStatus('choose');
		setUploadProjectMode(projects.length > 0 ? 'existing' : 'new');
		setUploadSelectedProject(projects.length > 0 ? projects[0].name : '');
		setUploadFileProgress(valid.map((f) => ({ name: f.name, progress: 0, done: false })));
		setShowUploadModal(true);
	}

	async function startUpload() {
		let targetProject: string | undefined;
		let targetFolder: string | undefined;
		const displayName =
			uploadProjectMode === 'existing'
				? projects.find((p) => p.name === uploadSelectedProject)?.display_name || ''
				: uploadProjectName.trim();

		if (uploadProjectMode === 'existing') {
			targetProject = uploadSelectedProject;
			if (uploadFolderMode === 'existing' && uploadSelectedFolder) {
				targetFolder = uploadSelectedFolder;
			} else if (uploadFolderMode === 'new' && uploadNewFolderName.trim()) {
				// Create folder first
				try {
					const f = await api.projects.createFolder(uploadSelectedProject, uploadNewFolderName.trim());
					targetFolder = f.name;
				} catch {
					/* will upload to loose clips */
				}
			}
		}
		// For new projects: don't set targetProject — let the first upload create it
		// Subsequent files will use the created project name
		setUploadStatus('uploading');
		setUploading(true);
		setUploadError(null);
		const autoExtract = useAutoExtractFrames.getState();
		const lastUploadedClips: string[] = [];
		try {
			const imageFiles = pendingFiles.filter((f) => isImage(f.name));
			const otherFiles = pendingFiles.filter((f) => !isImage(f.name));

			if (imageFiles.length > 0) {
				const idx = pendingFiles.indexOf(imageFiles[0]);
				const result = await api.upload.images(
					imageFiles,
					targetProject || undefined,
					(loaded, total) => patchProgress(idx, { progress: Math.round((loaded / total) * 100) }),
					targetFolder || undefined
				);
				if (result?.clips) for (const c of result.clips) if (c.name) lastUploadedClips.push(c.name);
				for (const f of imageFiles) patchProgress(pendingFiles.indexOf(f), { done: true, progress: 100 });
			}

			// Upload files — pass project/folder to API so clips go into the right place
			for (let fi = 0; fi < otherFiles.length; fi++) {
				const file = otherFiles[fi];
				const idx = pendingFiles.indexOf(file);
				let result: { clips?: { name?: string }[] };
				const onProgress = (loaded: number, total: number) =>
					patchProgress(idx, { progress: Math.round((loaded / total) * 100) });
				// First file may create the project; subsequent files use the created project
				const uploadName = !targetProject && fi === 0 ? displayName || undefined : undefined;
				if (isVideo(file.name)) {
					result = await api.upload.video(file, uploadName, autoExtract, onProgress, targetProject, targetFolder);
				} else if (isZip(file.name)) {
					result = await api.upload.frames(file, uploadName, onProgress);
				} else {
					continue;
				}
				if (result?.clips) {
					for (const c of result.clips) {
						if (c.name) lastUploadedClips.push(c.name);
						// After first upload in "new" mode, find the project it created
						// so subsequent files go into the same project
						if (fi === 0 && !targetProject) {
							const refreshed = await api.projects.list();
							const match = refreshed.find(
								(p) =>
									p.clips.some((cl) => cl.name === c.name) ||
									p.folders.some((f) => f.clips.some((cl) => cl.name === c.name))
							);
							if (match) targetProject = match.name;
						}
					}
				}
				patchProgress(idx, { done: true, progress: 100 });
			}

			const finalStatus: UploadStatus = autoExtract ? 'extracting' : 'done';
			setUploadStatus(finalStatus);
			await Promise.all([loadProjects(), refreshClips(), refreshJobs()]);

			// Auto-close after a moment if extraction is queued
			if (finalStatus === 'extracting') {
				setTimeout(() => setUploadStatus('done'), 2000);
			}
			setTimeout(
				() => {
					setShowUploadModal(false);
					if (lastUploadedClips.length === 1) router.push(`/clips/${encodeURIComponent(lastUploadedClips[0])}`);
				},
				finalStatus === 'done' ? 500 : 3000
			);
		} catch (e) {
			setUploadError(errMsg(e));
			setUploadStatus('done');
		} finally {
			setUploading(false);
		}
	}

	return {
		uploading,
		uploadProgress,
		uploadError,
		setUploadError,
		showUploadModal,
		setShowUploadModal,
		pendingFiles,
		uploadProjectName,
		setUploadProjectName,
		uploadProjectMode,
		setUploadProjectMode,
		uploadSelectedProject,
		setUploadSelectedProject,
		uploadFolderMode,
		setUploadFolderMode,
		uploadSelectedFolder,
		setUploadSelectedFolder,
		uploadNewFolderName,
		setUploadNewFolderName,
		uploadStatus,
		uploadFileProgress,
		handleFiles,
		startUpload,
	};
}

export type ClipUpload = ReturnType<typeof useClipUpload>;
