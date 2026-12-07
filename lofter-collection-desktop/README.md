# LOFTER 合集 Windows 便携版

这是独立的桌面项目。发布包的操作说明见 `使用说明.txt`。

## 开发

```bat
python -m pip install -r requirements.txt
python -m playwright install chromium
python desktop.py
```

`desktop.py` 启动仅绑定本机的界面服务和独立 Chromium 应用窗口。LOFTER 官方登录在单独的窗口中完成，登录状态存放在 Windows 本地应用数据目录。合集直接导出为 EPUB。

## 打包

```bat
python -m pip install PyInstaller==6.22.3
python build_release.py --work .build --output dist\LOFTER-Collection-Windows-x64.zip
```

请为每次打包指定一个新的构建目录。脚本将 Python 运行时、Playwright 驱动和完整 Chromium 一起打包。生成 ZIP 后，脚本会重新解压并在移除 Python PATH 的环境下运行离线验收，验证窗口启动、作者列表筛选和 EPUB 下载。
