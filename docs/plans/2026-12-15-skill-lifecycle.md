# Vòng đời skill do AI viết — đã làm và phần để lại (SELF-4)

## Đã làm trong lát cắt đầu

- Bảng `skill_usage` (migration `0030_skill_usage.sql`): lượt đọc, lượt sửa, mốc dùng, ghim, lưu trữ. Số đo nằm trong SQLite, đọc skill không tạo git commit.
- Trạng thái suy ra: `stale` khi quá 14 ngày không dùng, lưu trữ khi quá 30 ngày (`skill_stale_days`, `skill_archive_days`; `0` tắt). Chỉ skill `actors/*` chưa ghim.
- `SkillService.curate()` chạy lúc khởi động và mỗi 24 giờ (task `skills-curate`); chuyển vào `skills/.archive/`, không xoá. `restore`, `pin`, `unpin`.
- AI thấy nhãn cũ và thứ tự active trước stale; người dùng CLI `minions skills list|restore|pin|unpin` và Telegram `/skills` (nhãn "cũ N ngày", "Đã lưu trữ", nút "Khôi phục").

## Ngoài phạm vi (để lại, kèm nguồn)

| Việc | Vì sao để lại | Nguồn |
|---|---|---|
| Gộp skill trùng/gần giống bằng LLM (`consolidate`, chụp tar.gz trước khi chạy) | cần lượt LLM và bản chụp; ngoài một ticket | https://hermesagent.com/docs/user-guide/features/curator |
| `skill_manage patch` (sửa một đoạn `old_string` → `new_string`) | thay đổi API tool, cần thiết kế riêng | https://hermesagent.com/docs/user-guide/features/skills |
| Cổng duyệt cho skill AI viết (`skills.write_approval`) | cần hàng chờ duyệt và giao diện | https://hermesagent.com/docs/user-guide/features/skills |
| Trang web quản lý skill | web chưa có trang skill nào | (khảo sát code: `src/minions/web` không có endpoint skill) |
| Nút Ghim / Bỏ ghim trên Telegram | giữ lát cắt nhỏ; ghim qua CLI (giả định A-4) | https://hermesagent.com/docs/user-guide/features/curator |
| `lock` (chặn mọi thao tác ghi của AI lên skill) | chưa có nhu cầu; pin đủ cho việc chống lưu trữ | https://hermesagent.com/docs/user-guide/features/curator |
| Bảo vệ skill gắn với automation / cron | Minions chưa liên kết skill với automation | https://hermesagent.com/docs/user-guide/features/cron |
| Chạy dọn theo kiểm tra nhàn rỗi thay vì 24 giờ cố định | vòng 24 giờ đủ cho mốc theo ngày | https://hermesagent.com/docs/user-guide/features/curator |
| Xoá hẳn skill đã lưu trữ; chuyển skill giữa các AI | chủ ý không xoá trong lát cắt này | https://hermesagent.com/docs/user-guide/features/curator |
| Lượt review nền sau lượt làm việc để quyết lưu memory/skill | ý khác của bản nghiên cứu | https://hermesagent.com/docs/user-guide/features/memory |
