# KML2CAD (KML/KMZ -> DXF)

这个工具把 Google Earth Pro 导出的 `*.kml` / `*.kmz` 转成 CAD 的 `DXF` 文件。

- 不依赖 ODA File Converter
- 不需要额外安装其他 CAD 转换软件
- 支持拖拽使用
- 输出文件在输入文件同目录，文件名相同、扩展名改为 `.dxf`
- CAD 单位为米（默认使用本地 ENU 米坐标，避免 Web Mercator 面积畸变）
- 线要素输出为 2D 多段线（`LWPOLYLINE`），所有线顶点 `Z=0`
- 同时拖拽多个文件时，会自动合并成一个 DXF 文件

## 1. 打包 EXE

在当前目录双击运行：

`build_exe.bat`

打包完成后，exe 在：

`dist\KML2CAD.exe`

## 2. 拖拽使用

把 `xxx.kml` 或 `xxx.kmz` 拖到 `KML2CAD.exe` 上，自动生成：

- `xxx.dxf`

如果一次拖入多个 `kml/kmz`，会生成一个合并文件：

- `<第一个文件名>_merged.dxf`

## 3. 命令行使用（可选）

```powershell
KML2CAD.exe your_file.kml
KML2CAD.exe your_file.kmz
KML2CAD.exe your_file.kml --epsg 3857
```

参数说明：

- `--epsg`：可选，手动指定目标投影（米单位）。默认不填时使用本地 ENU 米坐标（更适合测面积/距离）

## 4. 依赖

- Python 3.10+
- ezdxf
- pyproj（可选，仅在使用 `--epsg` 时需要）

## 5. 关于 DWG

在“不依赖外部转换器/不安装额外软件”的前提下，本工具只输出 `DXF`。
