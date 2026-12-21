# README 图片源文件

`capabilities.html` 和 `architecture.html` 是 `docs/assets/ceo-agent-capabilities.png` 与
`docs/assets/ceo-agent-architecture.png` 的源文件，图标在 `icons.js`。改完文字或布局后，在仓库根目录重新渲染（2 倍分辨率）：

```bash
for n in capabilities architecture; do
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --disable-gpu \
    --hide-scrollbars --allow-file-access-from-files --force-device-scale-factor=2 \
    --window-size=1672,941 --screenshot="$PWD/docs/assets/ceo-agent-$n.png" \
    "file://$PWD/docs/assets/src/$n.html"
done
```

图里的说法要与 `docs/architecture.md` 的现行合同一致，例如 Audit 只读审核、由 System Executor 执行。
