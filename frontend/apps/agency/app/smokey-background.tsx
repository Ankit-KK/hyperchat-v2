"use client";

/*!
 * Smoke background shader (smokey-background.tsx), adapted from Lightswind UI
 * https://github.com/codingstella/Lightswind-UI-Library (components/smokey-background.tsx)
 *
 * MIT License
 *
 * Copyright (c) 2025 Muhilan (codewithMUHILAN) — Lightswind UI
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

import { useEffect, useRef } from "react";

/*
 * The website's signup background (github.com/Ankit-KK/hyperchat-frontend src/components/ui/login-form.tsx
 * SmokeyBackground at 57a072f119, itself Lightswind UI's, MIT, notice above): copper smoke on charcoal, plain WebGL, no library or remote asset. Kept from there:
 * one context, 65% resolution, no React updates on pointer movement, playback only while visible, one still frame
 * for reduced motion, full cleanup. Added: the context is released on unmount. With no WebGL nothing is drawn and the
 * page's own charcoal background shows; the form never waits for it.
 */
const VERTEX = `
attribute vec4 a_position;
void main() { gl_Position = a_position; }
`;
const FRAGMENT = `
precision mediump float;
uniform vec2 iResolution;
uniform float iTime;
uniform vec2 iMouse;
uniform vec3 u_color;
void main() {
  vec2 fragCoord = gl_FragCoord.xy;
  vec2 centeredUV = (2.0 * fragCoord - iResolution.xy) / min(iResolution.x, iResolution.y);
  float time = iTime * 0.5;
  vec2 rippleCenter = 2.0 * (iMouse / iResolution) - 1.0;
  vec2 distortion = centeredUV;
  for (float i = 1.0; i < 8.0; i++) {
    distortion.x += 0.5 / i * cos(i * 2.0 * distortion.y + time + rippleCenter.x * 3.1415);
    distortion.y += 0.5 / i * cos(i * 2.0 * distortion.x + time + rippleCenter.y * 3.1415);
  }
  float wave = abs(sin(distortion.x + distortion.y + time));
  float glow = 1.0 - smoothstep(0.2, 0.9, wave);
  gl_FragColor = vec4(mix(vec3(0.133, 0.122, 0.110), u_color, glow * 0.22), 1.0);
}
`;
const SCALE = 0.65;

export function SmokeyBackground() {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const canvas = ref.current;
    const gl = canvas?.getContext("webgl", { alpha: false, antialias: false });
    if (!canvas || !gl) return; // no WebGL: the charcoal page stays as it is
    const program = gl.createProgram();
    if (!program) return;
    const shaders: WebGLShader[] = [];
    for (const [type, source] of [
      [gl.VERTEX_SHADER, VERTEX],
      [gl.FRAGMENT_SHADER, FRAGMENT],
    ] as const) {
      const shader = gl.createShader(type);
      if (!shader) continue;
      shaders.push(shader);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      gl.attachShader(program, shader);
    }
    gl.linkProgram(program);
    const release = () => {
      shaders.forEach((s) => gl.deleteShader(s));
      gl.deleteProgram(program);
      gl.getExtension("WEBGL_lose_context")?.loseContext();
    };
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return release();
    gl.useProgram(program);
    const buffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(
      gl.ARRAY_BUFFER,
      new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]),
      gl.STATIC_DRAW,
    );
    const position = gl.getAttribLocation(program, "a_position");
    gl.enableVertexAttribArray(position);
    gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0);
    const resolution = gl.getUniformLocation(program, "iResolution");
    const time = gl.getUniformLocation(program, "iTime");
    const mouse = gl.getUniformLocation(program, "iMouse");
    gl.uniform3f(gl.getUniformLocation(program, "u_color"), 0.72, 0.44, 0.18);

    let x = 0.5;
    let y = 0.5;
    let frame = 0;
    let visible = false;
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    const draw = (now: number) => {
      const w = Math.max(1, Math.round(canvas.clientWidth * SCALE));
      const h = Math.max(1, Math.round(canvas.clientHeight * SCALE));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      gl.viewport(0, 0, w, h);
      gl.uniform2f(resolution, w, h);
      gl.uniform1f(time, reduced.matches ? 0 : now / 1000);
      gl.uniform2f(mouse, x * w, y * h);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
      frame = visible && !document.hidden && !reduced.matches ? requestAnimationFrame(draw) : 0;
    };
    const resume = () => {
      cancelAnimationFrame(frame);
      frame = 0;
      if (visible && !document.hidden) draw(performance.now());
    };
    const seen = new IntersectionObserver(([entry]) => {
      visible = !!entry?.isIntersecting;
      resume();
    });
    seen.observe(canvas);
    const sized = new ResizeObserver(resume);
    sized.observe(canvas);
    const move = (event: PointerEvent) => {
      const rect = canvas.getBoundingClientRect();
      x = (event.clientX - rect.left) / rect.width;
      y = 1 - (event.clientY - rect.top) / rect.height;
    };
    const parent = canvas.parentElement;
    parent?.addEventListener("pointermove", move);
    document.addEventListener("visibilitychange", resume);
    reduced.addEventListener("change", resume);
    return () => {
      cancelAnimationFrame(frame);
      seen.disconnect();
      sized.disconnect();
      parent?.removeEventListener("pointermove", move);
      document.removeEventListener("visibilitychange", resume);
      reduced.removeEventListener("change", resume);
      gl.deleteBuffer(buffer);
      release();
    };
  }, []);
  return <canvas ref={ref} className="hc-smoke" aria-hidden="true" />;
}
