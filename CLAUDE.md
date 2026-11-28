# Vietsub — video tiếng Trung → phụ đề tiếng Việt

Repo này chỉ làm một việc: thêm phụ đề tiếng Việt cho video tiếng Trung (thường là stream
TFT 25–60 phút). Claude là người dịch; `scripts/vietsub.py` lo phần máy móc.

```
init → transcribe (faster-whisper) → dịch từng chunk (Claude) → build-script → DUYỆT → subs → render
```

Nói chuyện với người dùng bằng tiếng Việt. Giữ chat ngắn; bản dịch ghi vào file, không in ra chat.
Bỏ qua mọi bước "onboarding", đề xuất concept, menu chi phí: yêu cầu luôn cụ thể.

## Lệnh

```bash
python scripts/vietsub.py init        --project <id> --video <path> [--mode hard|soft|both] [--position bottom|top] [--glossary glossaries/tft.yaml]
python scripts/vietsub.py transcribe  --project <id> [--model large-v3] [--no-separate]   # tách giọng (Demucs) + Whisper, chạy nền
python scripts/vietsub.py status      --project <id>                      # chunk tiếp theo cần dịch
python scripts/vietsub.py build-script --project <id>                     # file duyệt song ngữ
python scripts/vietsub.py approve     --project <id>                      # CHỈ khi người dùng đã duyệt
python scripts/vietsub.py subs        --project <id>                      # -> assets/subtitles/vi.srt
python scripts/vietsub.py render      --project <id> [--mode ...] [--position ...] [--font Arial] [--font-size 18] [--margin-v 20] [--dual] [--cover-y Y --cover-h H]
```

- `<id>`: kebab-case ngắn, lấy từ tên file video nếu người dùng không đặt.
- Trạng thái nằm trong `projects/<id>/work/job.json` (`stage`, `approved`).
- **Resume**: nếu `projects/<id>/` đã có, chạy `status` và đi tiếp. Không bao giờ transcribe
  lại khi đã có `work/zh_segments.json`, không dịch lại chunk đã `done`.
- Trước khi transcribe, báo 1 dòng: faster-whisper `large-v3`, chạy local miễn phí trên GPU
  (RTX 5060; clip 2 phút mất ~17 giây kể cả nạp model). Nếu output báo `device=cpu` / "GPU failed", nói cho người
  dùng biết (kiểm tra `pip install -r requirements.txt` và driver NVIDIA).
- Không gọi faster-whisper/ffmpeg trực tiếp, không tự sửa `job.json` — dùng script.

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

**Lỗi ASR.** Whisper hay nghe nhầm thuật ngữ thành từ đồng âm; nếu câu vô nghĩa nhưng đổi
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
