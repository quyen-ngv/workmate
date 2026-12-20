# Test tay SELF-4 — Vòng đời skill do AI viết

Mục tiêu: tự kiểm việc đếm lượt đọc, đánh dấu cũ, lưu trữ (không xoá), khôi phục và ghim.
Ca nào chạy được bằng lệnh có ghi **kết quả thật** (chạy ngày 2026-12-15, Windows, thư mục dữ liệu thử).

## Điều kiện đầu

- Dùng một thư mục dữ liệu thử, không dùng thư mục thật: `minions --home <thư mục thử> …`.
- `uv run minions --home <thử> init` đã chạy (tạo văn phòng, AI "Minions" và skill chuẩn trong `shared`).
- Mốc mặc định: cũ khi quá 14 ngày không dùng, lưu trữ khi quá 30 ngày (`skill_stale_days`, `skill_archive_days` trong `config.yaml`; `skill_archive_days: 0` tắt lưu trữ).

## Ca 1 — Đếm lượt đọc (cần AI chạy thật, không tự động hoá được bằng lệnh)

1. Trong một ticket, nhờ AI tạo skill bằng `skill_save` (ví dụ "release-check").
2. Ở ticket sau, nhờ AI đọc skill đó bằng `skill_read`.
3. Chạy `minions skills list`.
- Mong đợi: dòng `actor/<AI> · release-check · đang dùng · 1 lượt đọc · dùng lần cuối <hôm nay>`.
- Kiểm thêm: `git -C <thử>/skills log --oneline` không có commit nào sinh ra từ việc đọc.
  (Phần đếm và "đọc không tạo commit" có test tự động: `test_ac1_reads_and_saves_are_counted_and_reads_make_no_commit`.)

## Ca 2 — Đánh dấu cũ và lưu trữ với mốc nhỏ (đã chạy bằng lệnh)

Giả lập thời gian bằng cách sửa mốc trong DB thử (script `manual_seed.py` tạo skill, đặt `created_at=2020-01-01`, rồi chạy một lượt `curate()`; khi chạy văn phòng thật, lượt này tự chạy lúc khởi động và mỗi 24 giờ).

| Bước | Lệnh | Kết quả thật |
|---|---|---|
| tạo skill | `manual_seed.py <thử> create` | (không in gì) |
| liệt kê | `minions --home <thử> skills list` | `actor/Minions · release-check · đang dùng · 0 lượt đọc · dùng lần cuối 2026-12-15` |
| làm cũ | `manual_seed.py <thử> age` rồi `skills list` | `actor/Minions · release-check · cũ 2540 ngày · 0 lượt đọc · dùng lần cuối 2020-01-01` |
| dọn khi đã ghim | `skills pin release-check`, `manual_seed.py <thử> curate` | `Đã ghim skill 'release-check'.` / `archived: []` |
| dọn khi bỏ ghim | `skills unpin release-check`, `curate` | `Đã bỏ ghim skill 'release-check'.` / `archived: ['release-check']` |
| liệt kê | `skills list` | `actor/Minions · release-check · đã lưu trữ · 0 lượt đọc · lưu trữ 2026-12-15` |

- Kiểm thêm: thư mục `<thử>/skills/.archive/actors/Minions/release-check/SKILL.md` tồn tại, `<thử>/skills/actors/Minions/release-check` không còn; `git -C <thử>/skills log -1` là "office: archive skill actors/Minions/release-check (… ngày không dùng)".
- Đặt `skill_archive_days: 0` trong `config.yaml` rồi chạy lại `curate`: không skill nào bị lưu trữ, skill vẫn "cũ".

## Ca 3 — Khôi phục

1. Chạy `minions --home <thử> skills restore release-check`.
- Kết quả thật: `Đã khôi phục skill 'release-check' của Minions.`; `skills list` sau đó: `… · release-check · đang dùng · 0 lượt đọc · dùng lần cuối 2026-12-15`.
2. Trên Telegram `/skills`: mục "🗄 Đã lưu trữ (N)" → bấm "♻️ Khôi phục <tên>" → bot báo "Đã khôi phục skill <tên>" (cần bot thật; có test tự động `test_ac17_…`).
3. Tên đã bị chiếm: tạo lại skill cùng tên rồi khôi phục bản cũ → mong đợi lỗi 422 "đã có skill '<tên>'", skill mới không bị ghi đè (test `test_ac11_restore_refuses_…`).
4. AI đọc skill đã lưu trữ → lỗi "đã lưu trữ ngày …, nhờ người khôi phục" (test `test_ac12_…`).

## Ca 4 — Ghim

1. `minions skills pin <tên>`; chạy ca 2 với skill đó → skill ở yên (kết quả thật ở bảng ca 2: `archived: []`).
2. `minions skills unpin <tên>` → bị lưu trữ ở lượt dọn sau.
3. Lỗi: `minions --home <thử> skills pin ghost` → thật: `error: Skill 'ghost' not found`; `skills restore ghost` → thật: `error: Skill 'ghost' không có trong kho lưu trữ`.
- Ghim chỉ có trên CLI (Telegram không có nút ghim, xem docs/plans/2026-12-15-skill-lifecycle.md).

## Lệnh tự động

`uv run pytest -q -p no:cacheprovider tests/test_skill_lifecycle.py` → 30 passed.
