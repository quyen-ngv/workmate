# Ví dụ cho mỗi BR (SELF-6) — phần đã làm và phần còn lại

## Đã làm (lát đầu)
- Luật `R-BR-EXAMPLE` (`has_line`, mỗi BR ≥ 1 dòng `Ví dụ …:`) trong pack mặc định, pack `version` 3.
- Tiêu chí rubric `Q-SPEC`, hướng dẫn `instructions.breakdown`, mẫu `spec.md` có `Ví dụ 1:` / `Ví dụ 2:`.
- Tương thích: pack riêng `extends: default` nhận luật mới (có thể ghi đè `warn`); spec đã duyệt chỉ bị kiểm lại khi mở lại.

## Còn lại (chưa làm)
1. Phương án B: kiểu luật kiểm nội dung ví dụ (có `→`/số cụ thể) và đòi ≥ 2 ví dụ cho BR có ngưỡng; cảnh báo BR quá nhiều ví dụ (dấu hiệu gộp nhiều rule). Nguồn: cucumber.io Example Mapping.
2. Truy vết ví dụ → test: bảng "Kiểm thử" của design nhắc từng ví dụ; build đặt id ví dụ vào tên test (như `ac_coverage`).
3. BR dạng "với mọi…": đề xuất test property-based, báo phản ví dụ nhỏ nhất. Nguồn: kiro.dev/docs/specs/correctness.
4. Cho phép viết BR theo mẫu EARS. Nguồn: alistairmavin.com/ears.
5. Flow `code` (tài liệu `requirements`) chưa có khái niệm BR nên chưa áp dụng.
