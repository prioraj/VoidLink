"""
Wrapper invoking PyInstaller with a local Python 3.10.0 stdlib dis.get_instructions
workaround (bpo-45324: EXTENDED_ARG handling in dis._get_instructions_bytes).
Does NOT modify global Python installation.

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import dis
import opcode
import sys
from pathlib import Path

from PyInstaller.__main__ import run as pyi_run


def _patch_py310_dis() -> None:
    if sys.version_info[:3] != (3, 10, 0):
        return

    def _safe_unpack_opargs(code: bytes):
        extended_arg = 0
        for i in range(0, len(code), 2):
            op = code[i]
            if op >= opcode.HAVE_ARGUMENT:
                arg = code[i + 1] | extended_arg
                extended_arg = (arg << 8) if op == opcode.EXTENDED_ARG else 0
            else:
                arg = None
                extended_arg = 0
            yield (i, op, arg)

    orig_get_inst = dis._get_instructions_bytes

    def _fixed_get_instructions_bytes(
        code, varnames=None, names=None, constants=None, cells=None, linestarts=None, line_offset=0
    ):
        # Use proper EXTENDED_ARG accumulation instead of Python 3.10.0's buggy loop
        labels = dis.findlabels(code)
        starts_line = None
        for offset, op, arg in _safe_unpack_opargs(code):
            if linestarts is not None:
                starts_line = linestarts.get(offset, None)
                if starts_line is not None:
                    starts_line += line_offset
            is_jump_target = offset in labels
            argval = None
            argrepr = ""
            if arg is not None:
                argval = arg
                if op in opcode.hasconst and constants is not None:
                    if arg < len(constants):
                        argval, argrepr = dis._get_const_info(arg, constants)
                elif op in opcode.hasname and names is not None:
                    if arg < len(names):
                        argval, argrepr = dis._get_name_info(arg, names)
                elif op in opcode.hasjrel:
                    argval = offset + 2 + arg * 2
                    argrepr = f"to {argval}"
                elif op in opcode.hasjabs:
                    argval = arg * 2
                    argrepr = f"to {argval}"
                elif op in opcode.haslocal and varnames is not None:
                    if arg < len(varnames):
                        argval, argrepr = dis._get_name_info(arg, varnames)
                elif op in opcode.hascompare:
                    if arg < len(opcode.cmp_op):
                        argval = opcode.cmp_op[arg]
                        argrepr = argval
                elif op in opcode.hasfree and cells is not None:
                    if arg < len(cells):
                        argval, argrepr = dis._get_name_info(arg, cells)
                elif op == dis.FORMAT_VALUE:
                    argval, argrepr = dis.FORMAT_VALUE_CONVERTERS[arg & 0x3]
                    argval = (argval, bool(arg & 0x4))
                    if argval[1]:
                        argrepr = f"{argrepr}, with format" if argrepr else "with format"
            yield dis.Instruction(
                opcode.opname[op], op, arg, argval, argrepr, offset, starts_line, is_jump_target
            )

    _ = orig_get_inst
    dis._get_instructions_bytes = _fixed_get_instructions_bytes


def main() -> None:
    _patch_py310_dis()
    proj = Path(__file__).resolve().parent.parent
    staging = proj / "release-output" / "MyPC-Remote-AGY-staging"
    work = proj / "build-win"
    args = [
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name", "MyPC-Remote-AGY",
        "--distpath", str(staging),
        "--workpath", str(work),
        "--add-data", "web;web",
        "--hidden-import", "aiohttp",
        "--hidden-import", "cryptography",
        "--hidden-import", "PIL.ImageTk",
        "--hidden-import", "qrcode",
        "--hidden-import", "mss",
        "--hidden-import", "psutil",
        "--hidden-import", "cv2",
        "--hidden-import", "comtypes",
        "--collect-all", "dxcam",
        "--collect-all", "pystray",
        "--collect-all", "comtypes",
        str(proj / "main.py"),
    ]
    pyi_run(args)


if __name__ == "__main__":
    main()
