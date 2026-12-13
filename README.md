# RA3MODS

幻次元战争（CYMOD）启动器用的更新清单与更新核心。

## 目录

- `launcher.json` —— 启动器自身的版本清单（版本号、exe 大小、sha256）
- `mods.json` —— 模组版本清单（下载地址、大小、sha256）
- `src/` —— 启动器的更新核心源码，不是完整启动器
  - `updater_core.py`：查清单、下载到 .part、校验、替换自身 exe
  - `mod_updater.py`：模组安装、状态记录、回滚（依赖 updater_core）

两个模块必须放在同一目录，`mod_updater.py` 会从 `updater_core` 导入函数。

## 分发说明

本仓库的模组包仅授权幻次元战争制作组使用与分发，版权归制作组所有；
包内含有的原版资源版权归 EA 所有，不在本授权范围内。
