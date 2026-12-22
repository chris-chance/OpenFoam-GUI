# FoamGUI

A simple graphical interface for [OpenFOAM](https://www.openfoam.com/) that runs in your browser.
It is **one Python file with no dependencies** and it uses the OpenFOAM you already have installed.

![FoamGUI screenshot](docs/screenshot.png)

## Quick start

You need OpenFOAM and Python 3.7 or newer (already present on virtually every Linux system).

```bash
curl -LO https://raw.githubusercontent.com/chris-chance/OpenFoam-GUI/main/foamgui.py
python3 foamgui.py
```

Your browser opens with the GUI. That's it — nothing is installed. To remove it, delete the file.

Prefer git?

```bash
git clone https://github.com/chris-chance/OpenFoam-GUI.git
python3 OpenFoam-GUI/foamgui.py
```

## What it does

- **Finds your OpenFOAM automatically** — openfoam.com (v2xxx) and openfoam.org (v8–v12…) packages,
  source builds in `~/OpenFOAM`, the Debian/Ubuntu package, or whatever is already sourced in your shell.
  Several versions installed? Pick one from the drop-down.
- **Start from a tutorial** — search the tutorials shipped with your install and copy one into a working folder.
- **Open any existing case** with a folder browser.
- **Edit case files** (`controlDict`, `blockMeshDict`, boundary conditions, …) in the built-in editor.
- **One-click run buttons** for `blockMesh`, `snappyHexMesh`, `checkMesh`, `setFields`, the solver,
  `decomposePar` / parallel run / `reconstructPar`, and the case's own `Allrun` — only the ones that
  apply to the open case are shown. You can also type any other command.
- **Live log and live residual plot** while the solver runs, with a Stop button.
- **Quick settings** for end time, time step, write interval and number of cores.
- **Clean results** and **Open in ParaView**.

## Options

```
python3 foamgui.py [case_directory] [--port 8642] [--bashrc /path/to/OpenFOAM/etc/bashrc] [--no-browser]
```

- If OpenFOAM is not found automatically, pass `--bashrc` (or type the path into the box the GUI shows).
- **Windows:** run it inside WSL, where your OpenFOAM lives. The GUI opens in your Windows browser.
- **macOS:** run it from the terminal in which OpenFOAM works (e.g. after sourcing its `bashrc`).
- **Remote machine / cluster:** run `python3 foamgui.py --no-browser` there, forward the port with
  `ssh -L 8642:localhost:8642 you@server`, and open the printed link on your own computer.

## Security

FoamGUI can run commands as you, so it only listens on your own machine (`127.0.0.1`) and every
request needs the private key contained in the link it prints. Don't share that link, and don't use
`--host` to expose it on a network you don't trust.

## Troubleshooting

- *"OpenFOAM was not found"* — give it the path to your `etc/bashrc`, e.g. `/opt/openfoam12/etc/bashrc`
  or `/usr/lib/openfoam/openfoam2412/etc/bashrc`.
- *No tutorials listed* — some distributions package them separately (e.g. `openfoam-examples` on Ubuntu).
- *The browser did not open* — copy the link printed in the terminal into your browser.

## License

MIT — see [LICENSE](LICENSE).
