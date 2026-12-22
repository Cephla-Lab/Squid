"""Temporary (branch diag/ubuntu-2204-crash): print what each draw is given, before it is made."""
import sys

import numpy as np
from vispy.gloo import gl, glir

SIZES = {5126: 4, 5121: 1, 5123: 2, 5125: 4, 5120: 1, 5122: 2, 5124: 4}
real = glir.GlirProgram.draw


def _visual():
    f = sys._getframe(3)
    while f:
        s = f.f_locals.get("self")
        if f.f_code.co_name == "draw" and s is not None and "visuals" in type(s).__module__:
            if type(s).__name__ not in ("Program", "ModularProgram"):
                return type(s).__name__
        f = f.f_back
    return "?"


def _describe(self, mode, selection):
    parts = [f"{_visual()} mode={mode} selection={selection if len(selection) == 2 else '?'}"]
    for i in range(gl.glGetProgramParameter(self._handle, gl.GL_ACTIVE_ATTRIBUTES)):
        name = gl.glGetActiveAttrib(self._handle, i)[0]
        vbo = self._attributes.get(name, (0,))[0]
        have = 0
        if vbo:
            gl.glBindBuffer(gl.GL_ARRAY_BUFFER, vbo)
            have = int(gl.glGetBufferParameter(gl.GL_ARRAY_BUFFER, gl.GL_BUFFER_SIZE))
            gl.glBindBuffer(gl.GL_ARRAY_BUFFER, 0)
        parts.append(f"  attribute {name}: buffer {vbo} {have} bytes, args {self._attributes.get(name, (0, 0, 0, ()))[3]}")
    for name, (target, handle, unit) in self._samplers.items():
        tex = next((o for o in self._parser._objects.values() if getattr(o, "_handle", None) == handle
                    and "Texture" in type(o).__name__), None)
        parts.append(f"  texture {name}: {handle} unit {unit} {getattr(tex, '_shape_formats', None)}")
    for i in range(gl.glGetProgramParameter(self._handle, gl.GL_ACTIVE_UNIFORMS)):
        name, count, kind = gl.glGetActiveUniform(self._handle, i)
        try:
            value = np.asarray(gl.glGetUniform(self._handle, gl.glGetUniformLocation(self._handle, name)), float)
        except Exception as e:
            parts.append(f"  uniform {name}: {type(e).__name__}")
            continue
        bad = "" if np.isfinite(value).all() else "  <-- NOT FINITE"
        parts.append(f"  uniform {name}: {np.array2string(value.ravel(), precision=5, max_line_width=400)}{bad}")
    parts.append(f"  viewport {gl.glGetParameter(gl.GL_VIEWPORT)} frame {gl.glCheckFramebufferStatus(gl.GL_FRAMEBUFFER)}")
    return "\n".join(parts)


def draw(self, mode, selection, *args, **kwargs):
    try:
        text = _describe(self, mode, selection)
    except Exception as e:
        text = f"could not describe: {e!r}"
    print("DRAW", text, file=sys.stderr, flush=True)
    result = real(self, mode, selection, *args, **kwargs)
    print("DRAWN", file=sys.stderr, flush=True)
    return result


glir.GlirProgram.draw = draw
