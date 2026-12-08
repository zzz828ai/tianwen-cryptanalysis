# Tianwen Agent v1.0.0

[简体中文](README.zh-CN.md)

Tianwen Agent runs multi-agent cryptanalysis experiments locally. This source release includes a Web console, a GLM model profile, and synthetic examples for differential key recovery, hash collisions, and learning with errors (LWE).

## Quick start

In the `tianwen-agent` directory, use Python 3.10 or later to create a virtual environment and install the source release.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python run_tianwen.py --serve --port 8798
```

The console listens on the local loopback address by default. [Open the Web console](http://127.0.0.1:8798/)

In a second terminal, activate the same environment and set your Zhipu API key. Start the default synthetic SPN experiment and follow its progress in the console.

```bash
source .venv/bin/activate
export ZHIPU_API_KEY='your-api-key'
python run_tianwen.py --start
```

Both commands use `data/` under the source directory by default. To store run data elsewhere, pass the same `--data-dir` path to the console and the experiment.

## Model configuration

The default profile uses `glm-5` and reads the API key from `ZHIPU_API_KEY`. To use another compatible provider, copy the profile, set `endpoint` and `api_model`, and set `api_key_env` to the name of your key's environment variable. Pass the copied file with `--config`. [GLM profile](configs/models/glm.json)

## Synthetic examples

Pass a challenge path to `python run_tianwen.py --start --challenge`.

- [Toy SPN key recovery](configs/challenges/toy_spn_key_recovery.json)
- [Toy ARX collision](configs/challenges/toy_arx_collision.json)
- [Toy LWE secret recovery](configs/challenges/toy_lwe_secret_recovery.json)

## Offline tests

```bash
python -m pip install -e ".[scientific]"
python -m unittest discover -s tests
```

## License

The source is available for personal, academic, and other noncommercial use. Commercial use requires prior written permission from the copyright holders. [Tianwen Agent Noncommercial License](LICENSE)
