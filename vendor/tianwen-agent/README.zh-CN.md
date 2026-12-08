# 天问 Agent v1.0.0

[English](README.md)

天问 Agent 可在本地运行多智能体密码分析实验。这个源码版本内含 Web 控制台、GLM 模型配置，以及差分密钥恢复、哈希碰撞和带误差学习（LWE）的合成示例。

## 快速开始

在 `tianwen-agent` 目录中，使用 Python 3.10 或更高版本创建虚拟环境并安装源码。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python run_tianwen.py --serve --port 8798
```

控制台默认监听本机回环地址。[打开 Web 控制台](http://127.0.0.1:8798/)

另开一个终端，激活同一个虚拟环境，设置自己的智谱 API 密钥。启动默认的合成 SPN 实验后，可在控制台查看进度。

```bash
source .venv/bin/activate
export ZHIPU_API_KEY='your-api-key'
python run_tianwen.py --start
```

控制台和实验默认共用源码目录下的 `data/`。需要把运行数据放在其他位置时，请为两条命令传入相同的 `--data-dir` 路径。

## 模型配置

默认配置使用 `glm-5`，从 `ZHIPU_API_KEY` 读取密钥。接入其他兼容服务时，可复制该配置，修改 `endpoint` 和 `api_model`，并把 `api_key_env` 设为存放密钥的环境变量名。启动时用 `--config` 指定修改后的文件。[GLM 配置](configs/models/glm.json)

## 合成示例

运行 `python run_tianwen.py --start --challenge` 时，指定所选挑战的配置路径。

- [玩具 SPN 密钥恢复](configs/challenges/toy_spn_key_recovery.json)
- [玩具 ARX 碰撞](configs/challenges/toy_arx_collision.json)
- [玩具 LWE 秘密恢复](configs/challenges/toy_lwe_secret_recovery.json)

## 离线测试

```bash
python -m pip install -e ".[scientific]"
python -m unittest discover -s tests
```

## 许可证

源码可用于个人学习、学术研究及其他非商业用途。商业使用需事先获得权利人的书面许可。[天问 Agent 非商业许可证](LICENSE)
