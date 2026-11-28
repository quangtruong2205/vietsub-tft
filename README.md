# Vietsub

Thêm phụ đề tiếng Việt cho video tiếng Trung (stream 25–60 phút), chạy bằng Claude Code với
tài khoản subscription. Không cần API key: nhận dạng giọng nói chạy local bằng faster-whisper,
Claude dịch, FFmpeg burn/mux phụ đề.

Rút gọn từ [OpenMontage](https://github.com/calesthio/OpenMontage) (AGPL-3.0, xem `LICENSE`).

```
init → transcribe → Claude dịch từng chunk → build-script → DUYỆT → subs (vi.srt) → render
```

## Cấu trúc

| Đường dẫn | Vai trò |
|---|---|
| `scripts/vietsub.py` | Toàn bộ phần máy móc: ASR, chia chunk, kiểm tra bản dịch, tạo SRT, burn/mux |
| `CLAUDE.md` | Quy trình + quy tắc dịch cho Claude (giọng, xưng hô, thuật ngữ, lỗi ASR) |
| `.claude/commands/vietsub.md` | Slash command `/vietsub` |
| `glossaries/tft.yaml` | Glossary Trung → Việt cho TFT: từ lóng, viết tay (nên tự bổ sung) |
| `glossaries/tft_set<N>.yaml` | Tướng / biệt danh / tộc hệ / đồ / lõi của set N, sinh tự động |
| `scripts/tft_glossary.py` | Tải dữ liệu set từ datatft.com → `tft_set<N>.yaml` (chạy lại khi có set mới) |
| `input/` | Bỏ video nguồn vào đây (không commit) |
| `projects/<id>/` | Dữ liệu làm việc và output của từng video (không commit) |

## Cài đặt (1 lần)

- Python 3.10+, rồi cài theo thứ tự:
  ```bash
  pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128
  pip install -r requirements.txt
  ```
- `ffmpeg` / `ffprobe` có trong PATH
- GPU NVIDIA: `requirements.txt` đã gồm `nvidia-cublas-cu12` + `nvidia-cudnn-cu12` (CUDA 12,
  cuDNN 9); script tự nạp DLL từ các gói này, không cần cài CUDA Toolkit hay sửa PATH. Chỉ cần
  driver NVIDIA mới. Thiếu thì tự lùi về CPU (dòng `OK ... device=` cho biết đang chạy gì).

## Dùng

1. Bỏ video vào `input/`, ví dụ `input/stream_1029.mp4`.
2. Mở Claude Code trong thư mục này và gõ:
   ```
   /vietsub input/stream_1029.mp4
   ```
3. Claude transcribe (lâu nhất trên CPU), dịch từng chunk, rồi đưa câu mẫu + file duyệt song ngữ
   `projects/<id>/work/review_zh_vi.srt`. Sửa hoặc trả lời "duyệt".
4. Output nằm trong `projects/<id>/renders/`.

Bị ngắt giữa chừng (hết usage, tắt máy...)? Gõ lại đúng lệnh `/vietsub` — nó tiếp tục từ chunk
còn dở, không transcribe hay dịch lại.

## Tuỳ chọn render

| Cờ | Ý nghĩa |
|---|---|
| `--mode hard` | Burn vào `.mp4` (mặc định; encode lại cả video) |
| `--mode soft` | `.mkv` với track phụ đề bật/tắt, không encode lại, vài giây |
| `--position top` / `--margin-v N` | Đưa phụ đề lên trên / nâng lên nếu che shop TFT |
| `--dual` | Burn thêm dòng tiếng Trung phía trên tiếng Việt |
| `--cover-y Y --cover-h H` | Phủ dải đen che phụ đề có sẵn trong video gốc |

## Nhạc nền

`transcribe` mặc định tách giọng bằng Demucs (htdemucs, chạy GPU) rồi mới đưa cho Whisper, nên
nhạc nền không làm Whisper nghe nhầm. Giọng đã tách lưu ở `projects/<id>/work/asr/vocals.wav`
(nghe thử được). Câu nào nhạc to hơn giọng nói thì được gắn `flag: "music"`; Claude để trống nếu
đó là lời bài hát. Video của bạn không bị thay đổi: chỉ phần nhận dạng giọng dùng bản đã tách.
Muốn bỏ bước tách giọng: `--no-separate`.

## Lưu ý

- Whisper `large-v3` cho video 40 phút: ~3–6 phút trên GPU, 30–90 phút trên CPU.
- Phần dịch tốn usage nhất; Claude chỉ đọc từng chunk một nên video 40 phút vẫn hợp lý với gói Pro.
- Sau mỗi lần duyệt, thêm thuật ngữ đã xác nhận vào `glossaries/tft.yaml`.
- Nên xin phép streamer trước khi reupload.
