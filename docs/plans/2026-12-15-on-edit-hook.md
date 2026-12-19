# SELF-3: hook `on_edit` sau mỗi lần sửa file

Đã làm (lát cắt đầu): khoá profile `on_edit` + `on_edit_files` + `timeouts.on_edit` (mặc định 20 giây); `OfficeGate.after_tool`
trả `str | None`; `claude_sdk.post_tool_use` ghép ghi chú vào `additionalContext`; sự kiện run `hook`; trường web.
Logic ở `services/on_edit.py`.

Chưa làm (nguồn: bản nghiên cứu SELF-3, https://code.claude.com/docs/en/hooks, /checkpointing, /sub-agents):
- Kiro: đưa ghi chú về model (ACP `fs/write_text_file` không có chỗ trả nội dung; cần đường khác, vd. gộp vào lượt sau).
- Chặn việc sửa (PreToolUse), hook cho sự kiện khác, hook do AI tự khai báo.
- Formatter ghi đè file: IDE và checkpoint chưa tính tới.
- Checkpoint theo lượt và "quay lại trước lượt này" (`enable_file_checkpointing`, `rewind_files`).
- Subagent model rẻ, tool chỉ đọc cho việc dò code.
- "Summarize from here": nén một đoạn hội thoại có chọn lọc.
- Hook `Stop` trả `additionalContext` để buộc làm tiếp khi chưa đạt điều kiện (chat có sửa file).
