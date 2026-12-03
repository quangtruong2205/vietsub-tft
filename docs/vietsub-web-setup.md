# Vietsub trên trình duyệt (Bilibili) — cài trên máy mới

Xem video Bilibili tiếng Trung với phụ đề tiếng Việt hiện ngay trên trình phát của Bilibili.
Không tải video, không cần GPU. Máy chỉ cần Python + Claude Code + trình duyệt có Tampermonkey.

```
link Bilibili → fetch (lấy sub tiếng Trung) → Claude dịch từng chunk → serve (server local)
                                                                        ↓
                                     Tampermonkey userscript vẽ vietsub lên trình phát Bilibili
```

---

## 1. Cài một lần

### 1.1. Phần mềm

| Cần | Ghi chú |
|---|---|
| **Python 3.10+** | Chế độ web chỉ dùng thư viện chuẩn, **không cần** `pip install -r requirements.txt` (cái đó cho Whisper/OCR/lồng tiếng). |
| **Git** | Để lấy code. |
| **Claude Code** | Claude là người dịch. `npm install -g @anthropic-ai/claude-code` hoặc bản desktop. |
| **Trình duyệt** Edge / Chrome / Firefox | + extension **Tampermonkey**. |

### 1.2. Lấy code

```bash
git clone https://github.com/quangtruong2205/vietsub-tft.git
cd vietsub-tft
git checkout main   # nhánh main của repo vietsub-tft
```

Cần có đủ: `scripts/vietsub.py`, `web/vietsub.user.js`, `CLAUDE.md`, `glossaries/tft.yaml`,
`.claude/commands/`. (Nếu máy cũ còn thay đổi chưa commit thì commit + push trước, hoặc copy nguyên thư mục.)

Kiểm tra:
```bash
python scripts/vietsub.py --help
```

### 1.3. Cookie Bilibili (bắt buộc)

Bilibili chỉ trả phụ đề cho tài khoản đã đăng nhập.

1. Đăng nhập **bilibili.com** trên trình duyệt.
2. F12 → tab **Network** → F5 → bấm một request bất kỳ tới `bilibili.com`.
3. Mục **Request Headers** → copy **nguyên giá trị** của header `Cookie`.
4. Dán vào file `.bilibili_cookie` ở thư mục gốc repo (một dòng, không có chữ `Cookie:` ở đầu).

File này đã nằm trong `.gitignore` — **không commit, không gửi cho ai** (nó là phiên đăng nhập của bạn).
Cookie hết hạn sau vài tháng; khi `fetch` báo lỗi 412 hoặc "link phụ đề rỗng" thì lấy lại cookie.

### 1.4. Userscript

1. Chạy server (để mở cửa sổ này):
   ```bash
   python scripts/vietsub.py serve
   ```
   Mặc định cổng `8765`. **Giữ cổng 8765** — userscript gọi cứng `http://127.0.0.1:8765`.
2. Cài Tampermonkey, rồi mở `http://127.0.0.1:8765/vietsub.user.js` → bấm **Install**.
3. Chrome/Edge (Manifest V3): vào `chrome://extensions` / `edge://extensions` → bật **Developer mode**
   (và trong chi tiết Tampermonkey bật **Allow user scripts** nếu có), nếu không script sẽ không chạy.
4. Lần đầu script gọi tới `127.0.0.1`, Tampermonkey có thể hỏi quyền kết nối → chọn **Always allow**.

---

## 2. Mỗi lần xem một video

### 2.1. Lấy phụ đề và dịch

Mở Claude Code trong thư mục repo, dán link:

```
/vietsub https://www.bilibili.com/video/BV136k6z4Emi/
```

Claude sẽ tự chạy:
```bash
python scripts/vietsub.py fetch --url <link> [--page N]   # project: projects/bili-<BV>[-p<N>]
python scripts/vietsub.py status --project bili-<BV>       # rồi dịch từng chunk cho tới khi xong
```

- Video nhiều phần (P1, P2…): mỗi phần một project, thêm `--page N` (hoặc link có `?p=N`).
- `fetch` ưu tiên sub do uploader làm; không có thì lấy sub AI tiếng Trung (`ai-zh`) của Bilibili.
- Video **không có** sub tiếng Trung → không xem web được (phải tải video rồi dùng `init` + `transcribe`).

### 2.2. Xem

1. Chạy `python scripts/vietsub.py serve` (nếu chưa chạy).
2. Mở video trên bilibili.com → vietsub hiện trên trình phát.
3. **Tắt CC của Bilibili** để khỏi chồng chữ.

Không cần đợi dịch xong: server phát các chunk đã dịch, userscript tự tải lại mỗi 30 giây.

### 2.3. Phím tắt

| Phím | Tác dụng |
|---|---|
| `Alt+V` | Bật / tắt vietsub |
| `Alt+Z` | Hiện thêm dòng tiếng Trung |
| `Alt+↑` / `Alt+↓` | Dời phụ đề lên / xuống |
| `Alt+=` / `Alt+-` | Tăng / giảm cỡ chữ |
| `Alt+R` | Tải lại phụ đề ngay |

### 2.4. Sửa câu dịch

Sửa trực tiếp `projects/bili-<BV>/work/chunks/vi_NNN.jsonl` (hoặc nói Claude sửa), rồi `Alt+R` trên trang.

---

## 3. Mang bản dịch cũ sang máy mới

`projects/` nằm trong `.gitignore`, nên bản đã dịch không theo git. Muốn giữ thì copy các thư mục
`projects/bili-*` từ máy cũ sang cùng chỗ ở máy mới — `serve` sẽ phát luôn, không cần dịch lại.

---

## 4. Lỗi hay gặp

| Triệu chứng | Nguyên nhân / cách xử lý |
|---|---|
| `fetch` báo **412** hoặc "link phụ đề rỗng" | Thiếu / hết hạn cookie → làm lại mục 1.3. |
| Không thấy phụ đề trên trang | `serve` chưa chạy; hoặc Tampermonkey chưa bật Developer mode / Allow user scripts; hoặc chưa cho phép kết nối `127.0.0.1`. Thử mở `http://127.0.0.1:8765/api/ping` → phải thấy `{"ok": true}`. |
| Phụ đề không khớp video | Đang xem phần (P) khác với project đã fetch → `fetch --page N` cho đúng phần. |
| Chữ Việt và chữ Trung chồng nhau | Tắt CC của Bilibili. |
| `serve` báo cổng bận | Một `serve` khác đang chạy — dùng luôn cái đó hoặc tắt đi. |
| Python in lỗi Unicode trên Windows | Đặt `PYTHONIOENCODING=utf-8` (PowerShell: `$env:PYTHONIOENCODING='utf-8'`). |
