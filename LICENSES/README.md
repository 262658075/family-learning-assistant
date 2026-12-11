# Third-party notices

This project is licensed under AGPL-3.0 (see the root `LICENSE`). The following
third-party components are used at runtime or in the local delivery workflow;
their own licenses apply.

## Docker Engine

The offline delivery scripts (not part of this public source snapshot) include
Docker Engine static binaries. Docker Engine is licensed under Apache-2.0.
The license text is in `docker-engine-Apache-2.0.txt`.

Docker Desktop is **not** redistributed.

## Optional speech models

The optional local TTS models are deliberately **not committed** to this
repository. Piper and MeloTTS model files have their own upstream licenses and
are large; download them from the upstream project and review the model card
before use.

## Python / JavaScript dependencies

Dependencies are declared by `backend/pyproject.toml` (or `requirements` files)
and the frontend package files. Their licenses remain with their respective
authors; run your dependency-license scanner before redistributing a bundled
build.

## Fonts and images

The public source repository does not ship the private demo screenshots or the
commercial fonts used in the separate slide deck. Use fonts and images that you
have the right to redistribute.
