# 升級 sesame

照你當初安裝的方式，選一段整段複製、貼到終端機執行。會問一次 Mac 的登入密碼。

不確定當初怎麼裝的？先跑這行：

```bash
ls -l "$(which sesame)"
```

箭頭後面的路徑有 `pipx` 就是 pipx，有 `uv/tools` 就是 uv。

## 用 pipx 裝的（README 預設的方式）

```bash
sudo chown -R "$USER" "$(pipx environment --value PIPX_LOCAL_VENVS)/sesame"
pipx upgrade sesame
sudo "$(which sesame)" daemon install
sesame --version
```

## 用 uv 裝的

```bash
sudo chown -R "$USER" "$(uv tool dir)/sesame"
uv tool upgrade sesame
sudo "$(which sesame)" daemon install
sesame --version
```

## 跑完之後

1. 最後一行應該顯示 `sesame 0.1.1.dev…`。如果還是 `sesame 0.1.0`，代表沒升級到，把整段輸出傳給我。
2. 如果 Sesame.app 開著，關掉再重開。
3. 每支手機都用 USB 插上一次並解鎖，等 1–2 分鐘。WiFi 需要的配對記錄會自動補好，手機上不會跳任何視窗。之後拔線也能用 WiFi 連。

## 每一行在做什麼

- `chown`：舊版會讓以 root 身分執行的程式在安裝資料夾裡留下檔案，導致升級時出現 `Permission denied`。這行把檔案擁有者改回你自己。只有從舊版升級時需要；多跑一次也沒有影響。
- `upgrade`：下載最新版。
- `daemon install`：重新安裝背景服務，讓它改跑新版程式。不跑這行的話，背景服務會繼續用舊版。
- `--version`：確認目前的版本。

## 還是連不上

跑這行，把輸出傳給我：

```bash
sesame doctor
```
