import type { Clip, Project } from './api';

/** Every clip a project card shows. Folder clips come first, so deleting them all removes the project. */
export function projectClips(project: Project): Clip[] {
	return [...(project.folders || []).flatMap((f) => f.clips), ...project.clips];
}

/** The ticked clips. Ticks are kept by directory, so a same-named clip elsewhere is not ticked. */
export function tickedClips(projects: Project[], ticked: Set<string>): Clip[] {
	return projects.flatMap(projectClips).filter((c) => ticked.has(c.root_path));
}
