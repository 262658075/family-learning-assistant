# Optional speech models

The public source snapshot does **not** include speech model binaries.

The optional `tts` container can use a local Piper or MeloTTS model. Download
the model from its upstream project, review the model card/license, and place
the files here before building the container. Model files are ignored by Git.

For the default Piper fallback, use a Piper voice such as
`zh_CN-huayan-medium` (`.onnx` + `.onnx.json`). The frontend falls back to
browser speech when no local model is present, so a missing model does not
break text chat.

Do not commit large model files to the main repository. Prefer a GitHub
Release asset or Git LFS, and keep the upstream license/attribution alongside
the download instructions.
