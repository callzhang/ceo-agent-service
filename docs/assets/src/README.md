# README 图片源文件

`architecture.html` 是 README 顶图 `docs/assets/ceo-agent-architecture.png` 的源文件，图标在 `icons.js`。
风格沿用早先的 `docs/SYSTEM_DIAGRAM.png`（可用 `git show 708c821ef^:docs/SYSTEM_DIAGRAM.png` 取回对照）。改完文字或布局后，在仓库根目录重新渲染（2 倍分辨率）：

```bash
for n in architecture; do
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --disable-gpu \
    --hide-scrollbars --allow-file-access-from-files --force-device-scale-factor=2 \
    --window-size=1672,941 --screenshot="$PWD/docs/assets/ceo-agent-$n.png" \
    "file://$PWD/docs/assets/src/$n.html"
done
```

图里的说法要与 `docs/architecture.md` 的现行合同一致，例如 Audit 只读审核、由 System Executor 执行。
