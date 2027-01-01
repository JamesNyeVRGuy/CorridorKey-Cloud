/** Number of passes stacked in rows in the hero clip, from top to bottom. */
const PASS_COUNT = 4;
/** Rows cropped at each edge of a pass, so video compression can't bleed in its neighbour. */
const ROW_INSET = 2;
const DIVIDER_WIDTH = 2;

const VERTEX_SHADER = `
attribute vec2 corner;
varying vec2 pos;
void main() {
	pos = vec2(corner.x + 1.0, 1.0 - corner.y) / 2.0;
	gl_Position = vec4(corner, 0.0, 1.0);
}`;

// pos runs from 0 to 1, left to right and top to bottom.
const FRAGMENT_SHADER = `
precision highp float;
varying vec2 pos;
uniform sampler2D clip;
uniform vec3 edges;      // where each section starts at the top, 0 to 1
uniform float slant;     // how far the edges lean left from top to bottom, 0 to 1
uniform float width;     // canvas width in pixels
uniform float divider;   // divider width in pixels
uniform vec2 cover;      // visible part of a pass, like object-fit: cover
uniform vec2 anchor;     // like object-position
uniform vec2 row;        // inset and height of the usable part of a pass, in clip heights

vec3 pass(float index) {
	vec2 uv = (pos - anchor) * cover + anchor;
	return texture2D(clip, vec2(uv.x, index / ${PASS_COUNT}.0 + row.x + uv.y * row.y)).rgb;
}

void main() {
	vec3 d = (pos.x - edges + slant * pos.y) * width + 0.5;
	vec3 open = clamp(d, 0.0, 1.0);
	vec3 line = open - clamp(d - divider, 0.0, 1.0);
	vec3 color = pass(0.0);
	color = mix(color, pass(1.0), open.x);
	color = mix(color, pass(2.0), open.y);
	color = mix(color, pass(3.0), open.z);
	color = mix(color, vec3(1.0, 0.949, 0.012), max(line.x, max(line.y, line.z)));
	gl_FragColor = vec4(color, 1.0);
}`;

export interface HeroRenderer {
	/** Copy the video's current frame to the graphics card. */
	upload(video: HTMLVideoElement): void;
	/** Match the canvas to its size on the page. */
	resize(): void;
	/** Draw the last uploaded frame. `edges` are the section starts in % of the width. */
	draw(edges: readonly number[]): void;
	dispose(): void;
}

/**
 * Draws the four passes of the hero clip into one canvas.
 *
 * Uses WebGL because a 2D canvas can make the browser read every video frame back from the graphics
 * card, which took Firefox 95 ms per frame. Returns null when there is no hardware WebGL.
 */
export function createHeroRenderer(canvas: HTMLCanvasElement, slantPercent: number): HeroRenderer | null {
	const gl = canvas.getContext('webgl', {
		alpha: false,
		antialias: false,
		depth: false,
		failIfMajorPerformanceCaveat: true,
		powerPreference: 'low-power',
	});
	const program = gl?.createProgram();
	if (!gl || !program) return null;

	for (const [type, source] of [
		[gl.VERTEX_SHADER, VERTEX_SHADER],
		[gl.FRAGMENT_SHADER, FRAGMENT_SHADER],
	] as const) {
		const shader = gl.createShader(type);
		if (!shader) return null;
		gl.shaderSource(shader, source);
		gl.compileShader(shader);
		gl.attachShader(program, shader);
	}
	gl.linkProgram(program);
	if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return null;
	gl.useProgram(program);

	gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
	gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
	const corner = gl.getAttribLocation(program, 'corner');
	gl.enableVertexAttribArray(corner);
	gl.vertexAttribPointer(corner, 2, gl.FLOAT, false, 0, 0);

	gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
	gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
	gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
	gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

	const uniform = (name: string) => gl.getUniformLocation(program, name);
	const edgesAt = uniform('edges');
	const widthAt = uniform('width');
	const dividerAt = uniform('divider');
	const coverAt = uniform('cover');
	const anchorAt = uniform('anchor');
	const rowAt = uniform('row');
	gl.uniform1f(uniform('slant'), slantPercent / 100);

	let clipWidth = 0;
	let clipHeight = 0;

	function fit() {
		if (!gl || !clipWidth || !canvas.width) return;
		const passHeight = clipHeight / PASS_COUNT - ROW_INSET * 2;
		const ratio = canvas.width / canvas.height / (clipWidth / passHeight);
		gl.uniform2f(coverAt, Math.min(1, ratio), Math.min(1, 1 / ratio));
		gl.uniform2f(rowAt, ROW_INSET / clipHeight, passHeight / clipHeight);
	}

	return {
		upload(video) {
			gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, video);
			if (video.videoWidth !== clipWidth || video.videoHeight !== clipHeight) {
				clipWidth = video.videoWidth;
				clipHeight = video.videoHeight;
				fit();
			}
		},
		resize() {
			const scale = Math.min(window.devicePixelRatio || 1, 2);
			canvas.width = Math.max(1, Math.round(canvas.clientWidth * scale));
			canvas.height = Math.max(1, Math.round(canvas.clientHeight * scale));
			gl.viewport(0, 0, canvas.width, canvas.height);
			gl.uniform1f(widthAt, canvas.width);
			gl.uniform1f(dividerAt, DIVIDER_WIDTH * scale);
			const [x, y] = getComputedStyle(canvas).objectPosition.split(' ').map(parseFloat);
			gl.uniform2f(anchorAt, x / 100, y / 100);
			fit();
		},
		draw(edges) {
			gl.uniform3f(edgesAt, edges[0] / 100, edges[1] / 100, edges[2] / 100);
			gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
		},
		dispose() {
			gl.getExtension('WEBGL_lose_context')?.loseContext();
		},
	};
}
