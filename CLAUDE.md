# Vietsub — video tiếng Trung → phụ đề tiếng Việt

Repo này chỉ làm một việc: thêm phụ đề tiếng Việt cho video tiếng Trung (thường là stream
TFT 25–60 phút). Claude là người dịch; `scripts/vietsub.py` lo phần máy móc.

```
init → transcribe (faster-whisper, từ giọng nói)  ┐
     → ocr (RapidOCR, từ phụ đề cứng trong video) ┴→ dịch từng chunk (Claude) → build-script → DUYỆT → subs → render
                     (theo yêu cầu) screen + overlay: dịch chữ Trung khác trên màn hình ┘
                     (theo yêu cầu, sau approve) dub: thay giọng Trung bằng giọng AI tiếng Việt → render
fetch (link Bilibili, lấy sub AI có sẵn, không tải video) → dịch từng chunk → xem trên web (serve + userscript)
```

Nói chuyện với người dùng bằng tiếng Việt. Giữ chat ngắn; bản dịch ghi vào file, không in ra chat.
Bỏ qua mọi bước "onboarding", đề xuất concept, menu chi phí: yêu cầu luôn cụ thể.

## Lệnh

```bash
python scripts/vietsub.py init        --project <id> --video <path> [--mode hard|soft|both] [--position bottom|top] [--glossary glossaries/tft.yaml]
python scripts/vietsub.py transcribe  --project <id> [--model large-v3] [--no-separate]   # tách giọng (Demucs) + Whisper, chạy nền
python scripts/vietsub.py ocr         --project <id> [--fps 5] [--band-y Y --band-h H]  # đọc phụ đề cứng tiếng Trung
python scripts/vietsub.py screen      --project <id> --at 01:23           # OCR cả frame, liệt kê ô chữ đánh số
python scripts/vietsub.py overlay     --project <id> --at 01:23 --item "3=..." [--item "4+5=..."] [--start T --end T]
python scripts/vietsub.py overlay     --project <id> --list | --remove ID
python scripts/vietsub.py dub         --project <id> [--voice "Preset"] [--clone | --ref-at MM:SS] [--max-speed 1.35] [--bg-volume 1.0] [--no-duck]
python scripts/vietsub.py status      --project <id>                      # chunk tiếp theo cần dịch
python scripts/vietsub.py build-script --project <id>                     # file duyệt song ngữ
python scripts/vietsub.py approve     --project <id>                      # CHỈ khi người dùng đã duyệt
python scripts/vietsub.py subs        --project <id>                      # -> assets/subtitles/vi.srt
python scripts/vietsub.py render      --project <id> [--mode ...] [--position ...] [--font Arial] [--font-size 18] [--margin-v N] [--dual] [--cover-y Y --cover-h H] [--no-cover] [--audio auto|orig|dub|both] [--no-subs]
```

- `<id>`: kebab-case ngắn, lấy từ tên file video nếu người dùng không đặt.
- Trạng thái nằm trong `projects/<id>/work/job.json` (`stage`, `approved`).
- **Resume**: nếu `projects/<id>/` đã có, chạy `status` và đi tiếp. Không bao giờ transcribe
  lại khi đã có `work/zh_segments.json`, không dịch lại chunk đã `done`.
- Trước khi transcribe, báo 1 dòng: faster-whisper `large-v3`, chạy local miễn phí trên GPU
  (RTX 5060; clip 2 phút mất ~17 giây kể cả nạp model). Nếu output báo `device=cpu` / "GPU failed", nói cho người
  dùng biết (kiểm tra `pip install -r requirements.txt` và driver NVIDIA).
- Không gọi faster-whisper/ffmpeg trực tiếp, không tự sửa `job.json` — dùng script.

## Xem trên Bilibili (link video, không tải về)

Người dùng gửi link `bilibili.com/video/BV...` / `b23.tv/...` → không `init`, dùng `fetch`:
```bash
python scripts/vietsub.py fetch --url <link> [--page N] [--project id]   # id mặc định bili-<BV>[-p<N>]
python scripts/vietsub.py serve [--port 8765]                            # người dùng tự chạy, để mở
```
1. `fetch` lấy phụ đề tiếng Trung của video (ưu tiên sub do uploader làm, không có thì `ai-zh`) → `zh_segments.json`
   + chunk như bình thường. Cần cookie đăng nhập của người dùng trong file `.bilibili_cookie` (gitignored):
   F12 trên bilibili.com → Network → một request bất kỳ → copy nguyên giá trị header `Cookie`. Lỗi 412 /
   "link phụ đề rỗng" = thiếu hoặc hết hạn cookie → nhờ người dùng cập nhật, không tự tìm cách vượt.
   Video không có sub tiếng Trung → báo người dùng (hướng khác: tải video bằng yt-dlp rồi `init` + `transcribe`).
2. Dịch theo vòng lặp `status` như mục "Dịch". Sub `ai-zh` là ASR của Bilibili → hay sai đồng âm
   thuật ngữ, xử lý như lỗi ASR. Video nhiều phần (P1, P2…) → mỗi phần 1 project.
3. **Không có cổng duyệt** cho xem web (xem cá nhân): `serve` phát ngay các chunk đã dịch xong, userscript
   tự tải lại mỗi 30 s, nên người dùng có thể bắt đầu xem khi Claude còn đang dịch. Dịch xong báo
   1 dòng (số câu, câu trống, thuật ngữ không chắc). Muốn sửa câu → sửa `vi_NNN.jsonl`, trang web tự cập nhật
   (Alt+R để tải lại ngay).
4. Userscript `web/vietsub.user.js` (Tampermonkey): cài một lần qua `http://127.0.0.1:8765/vietsub.user.js`
   khi `serve` đang chạy. Phím: Alt+V bật/tắt, Alt+Z thêm dòng tiếng Trung, Alt+↑/↓ vị trí, Alt+=/- cỡ chữ.
   Nên tắt CC của Bilibili để không chồng chữ.
5. Muốn xuất file video sau đó: tải video, `fetch --url <link> --project <id> --video <file> --force`
   (giữ nguyên các chunk vi đã dịch), rồi duyệt / `subs` / `render` như bình thường.

## Nguồn phụ đề: giọng nói hay phụ đề cứng

- Video **đã có phụ đề tiếng Trung in sẵn** (burned-in) → dùng `ocr` thay cho `transcribe`
  (chính xác hơn ASR, không cần tách giọng). Người dùng nói "từ subtitle có sẵn", "video có sub
  Trung" → `ocr`. Không rõ thì xem 1 frame (`screen --at <giữa video>`) rồi chọn.
- `ocr` tự tìm dải phụ đề (dòng chữ thay đổi liên tục ở nửa dưới), in `Subtitle band: y=.. h=..`
  và lưu `work/ocr_band.jpg` có khung vàng. **Mở ảnh đó kiểm tra** khung ôm đúng phụ đề; sai thì chạy lại
  `ocr --force --band-y Y --band-h H`. Phụ đề ở trên cùng / không tìm được → tự nhìn ảnh rồi truyền band.
- Chạy PyTorch CUDA (~30 ms/frame, video 60 phút ~5–10 phút). Output `device=cpu` → báo người dùng (rất chậm).
- Dòng `flag: "suspect_ocr"` = OCR kém tin cậy: chữ có thể sai nét (己/已, 未/末, 人/入) → đoán theo ngữ cảnh.
  Chữ vô nghĩa hoàn toàn (logo, watermark lọt vào band) → để trống.
- `render` của project OCR **tự che dải phụ đề gốc** bằng dải đen và đặt vietsub lên đó
  (`--no-cover` để bỏ, `--cover-y/--cover-h` để chỉnh).

## Chữ tiếng Trung trên màn hình (chỉ khi người dùng yêu cầu)

Áp dụng cho mọi project (OCR hay transcribe). Chỉ dịch đúng chỗ người dùng chỉ, không quét cả video.

Người dùng nói "dịch chữ ở 01:23", "dịch cái bảng lúc 5:10"...:
1. `screen --at 01:23` → in danh sách ô chữ đánh số + toạ độ, lưu `work/screen/<t>_boxes.jpg`.
   Mở ảnh để hiểu bố cục (ô nào là tiêu đề, ô nào là chú thích). Bỏ qua ô `[subtitle band]` (đã có vietsub).
2. `overlay --at 01:23 --item "3=<tiếng Việt>" --item "5+6=<tiếng Việt>"` — `N+M` gộp nhiều dòng
   thành một hộp. Bản dịch ngắn gọn, cùng glossary/quy tắc thuật ngữ. Script tự tìm khoảng thời gian
   chữ còn hiện và màu nền, rồi in `OK overlay #id mm:ss-mm:ss`. Khoảng sai → `--remove id` rồi thêm lại với `--start/--end`.
3. Người dùng chỉ nói "dịch chữ trên màn hình" mà không nói giờ → hỏi mốc thời gian.
4. Overlay chỉ burn được ở mode `hard`. Sau đó chạy `render` (không cần duyệt lại phần lời thoại đã approve);
   xem `renders/check_overlay_<id>.jpg`: hộp phải che hết chữ Trung, chữ Việt đọc được.

## Lồng tiếng Việt (chỉ khi người dùng yêu cầu)

Người dùng muốn "bỏ giọng Trung", "lồng tiếng", "giọng AI đọc" → sau khi bản dịch đã **approve**:
1. `dub` — Demucs tách giọng gốc khỏi nhạc/tiếng game (dùng lại `work/asr/accomp.flac` nếu `transcribe`
   đã tạo), VieNeu-TTS v3 Turbo (local GPU) đọc bằng **giọng có sẵn "Trúc Ly"** (nữ, giọng Bắc,
   tự nhiên — mặc định theo ý người dùng, không clone), sinh từng dòng, tăng tốc (≤ `--max-speed`) cho vừa khoảng trống, trộn với nền
   (nền tự nhỏ đi khi có giọng) → `assets/audio/dub_vi.m4a`. 30 s video ~25 s kể cả nạp model.
   - Đổi giọng: `--voice "Ngọc Huyền"` / "Đoan Trang" (nữ Bắc), "Thùy Dung" (nữ Nam), "Hải Đăng" / "Quốc Tuấn" (nam Bắc)…
   - Chỉ clone giọng streamer khi người dùng yêu cầu rõ: `--clone` (tự chọn đoạn mẫu `work/dub/ref.wav`)
     hoặc `--ref-at MM:SS`.
   - Có cache theo dòng: sửa vài dòng vi rồi chạy lại `dub` chỉ sinh lại các dòng đó. `--redo` = sinh lại hết.
   - `sped_up` / `delayed>1s` nhiều → câu vi quá dài so với lời gốc; rút gọn các câu đó rồi chạy lại.
2. `render` tự dùng audio lồng tiếng (`--audio auto`). `--audio both` = 2 track (Việt mặc định + gốc);
   `--audio orig` = giữ giọng Trung; `--no-subs` = chỉ lồng tiếng, không burn vietsub.
3. Nhắc người dùng nghe thử 1 đoạn. Audio có watermark AI ẩn của VieNeu. Nếu dùng `--clone`: clone giọng
   người thật để đăng lại cần sự đồng ý của người đó — nói 1 dòng.

## Dịch (bước tốn token nhất)

1. Đọc glossary **một lần** cho cả video: `glossaries/tft.yaml` (từ lóng, viết tay) và file dữ liệu
   set đúng với video `glossaries/tft_set<N>.yaml` (tướng, biệt danh, tộc hệ, đồ, lõi — sinh bởi
   `python scripts/tft_glossary.py [--season N]`). Khi hai file khác nhau, `tft.yaml` thắng.
   Video có tên tướng không có trong file set → có thể là set khác; dùng tên tiếng Anh chính thức.
2. Vòng lặp: `status` in ra `NEXT read <zh file> -> write <vi file>`. Đọc ĐÚNG 1 file zh, ghi
   file vi tương ứng, chạy lại `status`. Không đọc tất cả chunk cùng lúc. Để giữ giọng và xưng hô,
   có thể đọc ~5 dòng cuối của file vi trước đó.
3. Nếu `status` báo chunk INVALID, chỉ sửa các id được liệt kê.

Input (`zh_NNN.jsonl`) → output (`vi_NNN.jsonl`), cùng id, cùng thứ tự, không thêm gì khác:
```json
{"id": 128, "t": "12:41", "zh": "这把我们直接D到八级找四费卡", "flag": "suspect_asr"}
{"id": 128, "vi": "Ván này mình roll thẳng lên cấp 8 tìm tướng 4 vàng"}
```

### Quy tắc dịch

**Giọng.** Stream game thoải mái: viết tiếng Việt nói tự nhiên như streamer TFT Việt, không văn sách.
- Streamer gọi chat (兄弟们, 家人们, 老铁们, 宝宝们) → "anh em", "mọi người".
- Streamer tự xưng (我) → "mình", giữ nhất quán cả video.
- Giữ năng lượng: cảm thán, đùa, mức độ chửi thề tương đương, không thổi phồng.

**Thuật ngữ.** Theo glossary tuyệt đối. Người chơi Việt giữ nhiều từ tiếng Anh (roll, carry,
reroll, top 1, augment, item) — ưu tiên cách họ thật sự nói. Tên tướng/tộc/item: dùng tên tiếng
Anh chính thức trên server VN (金克丝 → Jinx, 卡莎 → Kai'Sa). Không chắc biệt danh chỉ tướng nào
thì để pinyin và ghi vào danh sách "không chắc".

**Là phụ đề, không phải văn xuôi.**
- Mỗi dòng ngắn, tối đa ~80 ký tự; lược từ đệm (那个, 就是, 然后, 对对对, 嗯) thay vì dịch từng chữ.
- Một dòng output cho mỗi id. Không gộp, không tách id — timing phụ thuộc vào đó.
- Số viết bằng chữ số (8 máu, cấp 7, 50 vàng).

**Được phép để trống (`"vi": ""`)** cho: dòng `suspect_asr` rõ là Whisper ảo giác
("字幕由Amara.org社区提供", "请不吝点赞订阅", "嗯嗯嗯" dài), từ đệm vô nghĩa đứng một mình,
lời bài hát nhạc nền. Không để trống chỉ vì khó — dịch theo phỏng đoán tốt nhất.

**Nhạc nền.** `transcribe` mặc định tách giọng bằng Demucs trước khi chạy Whisper, nên nhạc
không lẫn vào. Dòng có `flag: "music"` là chỗ nhạc to hơn giọng nói — thường là lời bài hát
(câu thơ/ca từ, lặp điệp khúc, không liên quan ván game) → để trống. Nếu nội dung rõ ràng là
streamer đang nói (bình luận game, nói với chat) thì vẫn dịch bình thường.

**Lỗi ASR/OCR.** Whisper hay nghe nhầm thuật ngữ thành từ đồng âm; nếu câu vô nghĩa nhưng đổi
đồng âm thì thành thuật ngữ TFT, dịch theo nghĩa TFT.

**Donate / đọc chat.** Giữ nguyên username (hoặc pinyin), dịch nội dung.

**Bẫy hay gặp:** 卡 là tướng/unit (không phải "thẻ"), 费 là giá tướng ("tướng 4 vàng", không
phải "phí"), 吃鸡 là "top 1".

## Duyệt (cổng bắt buộc)

Khi `status` báo đủ chunk: chạy `build-script`, rồi trình bày ngắn gọn:
1. Số dòng, số dòng trống.
2. 8–10 câu mẫu rải khắp video (timestamp | zh | vi).
3. Thuật ngữ/tên đã đoán mà không chắc (tối đa ~10); gợi ý thêm cái đã xác nhận vào glossary.
4. Đường dẫn file duyệt `projects/<id>/work/review_zh_vi.srt` (mở cùng video bằng VLC / Subtitle Edit).

Rồi **DỪNG LƯỢT**. Người dùng sửa → sửa các dòng trong `vi_NNN.jsonl` (grep theo từ để tìm hết),
chạy lại `build-script`, chỉ trình bày phần thay đổi, dừng lượt. Người dùng duyệt ("ok", "duyệt",
"được") → `approve`, rồi đi thẳng `subs` và `render`.

## Subs + render

- `subs`: ngắt dòng ≤ 42 ký tự, ≤ 2 dòng/cue, kéo dài cue ngắn (~17 ký tự/giây). Nếu `too_fast`
  > ~5% số cue, nói 1 dòng (nên rút gọn các câu đó trong vi chunks rồi build-script/approve/subs lại).
  Không sửa tay `vi.srt` — nó được sinh lại từ chunk.
- `render`: `hard` = burn vào `.mp4` (encode lại cả video, chậm); `soft` = `.mkv` có track phụ đề
  bật/tắt, vài giây; `both`. `--dual` burn thêm dòng tiếng Trung phía trên. `--cover-y/--cover-h`
  phủ dải đen che phụ đề có sẵn trong video gốc.
- TFT: shop và bench nằm ở dưới. Nếu phụ đề che shop → `--position top` hoặc tăng `--margin-v`.
  Font phải có dấu tiếng Việt (Arial, Roboto, Segoe UI, Be Vietnam Pro).
- Kiểm tra: mở `projects/<id>/renders/check_*.jpg` (frame ở 10/50/90%), xác nhận dấu hiển thị
  đúng, đọc được, không che UI quan trọng; thời lượng khớp video gốc.
- Báo người dùng: đường dẫn output, thời lượng, 1 dòng về frame check.
