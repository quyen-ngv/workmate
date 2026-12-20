# Chạy actor qua CLI (ACP)

Actor có model `<tiền tố>` hoặc `<tiền tố>:<model>` chạy qua CLI của tiền tố đó, bằng một runtime ACP chung (`src/mimions/runtimes/acp.py`). Hồ sơ từng CLI (lệnh, cờ, lệnh cài, lệnh đăng nhập) nằm ở `src/mimions/domain/cli_agents.py`; CLI đổi cờ ở bản sau thì chỉ sửa hồ sơ.

| CLI | Tiền tố model | Lệnh office chạy | Gate | MCP (office tools) | Usage | Resume | Lệnh kiểm đăng nhập |
|---|---|---|---|---|---|---|---|
| Kiro | `kiro` | `kiro-cli acp --agent-engine=v3 --auth-method=cli` | Có: file, lệnh, quyền đều qua ToolGate | Có | Credits; token khi CLI báo | Có (`session/load`) | `kiro-cli whoami` |
| Codex | `codex` | `codex-acp -c model="<model>"` | Không: Codex tự áp patch trong sandbox → chạy `sandbox_mode="workspace-write"`, run ghi "không chặn được tool" | Có | Token khi CLI báo; cost ước tính theo bảng giá, không có giá → "không đo được" | Có khi CLI báo `loadSession` | `codex login status` |
| Gemini CLI | `gemini-cli` | `gemini --acp --model <model>` | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → vẫn khởi run, lỗi auth giữa run → chờ đăng nhập |
| opencode | `opencode` | `opencode acp` (model đặt bằng `session/set_model`; `OPENCODE_PERMISSION` bắt mọi sửa file/lệnh phải xin quyền) | Có | Có | Như Codex | Có khi CLI báo `loadSession` | `opencode auth list` |
| Qwen Code | `qwen-code` | `qwen --acp --model <model>` | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → như Gemini CLI |

- Máy chưa cài CLI: không khởi run; ticket chờ như chờ đăng nhập (comment có lệnh cài + lệnh đăng nhập), kiểm lại mỗi `network_probe_s` giây, quá 24 giờ → in_review.
- Usage không báo token → token và cost hiện "không đo được", không hiện 0.
- Mạng: chỉ Kiro có địa chỉ API cố định để thăm dò trước run và khi chờ mạng. 4 CLI còn lại gọi nơi do cấu hình của chúng quyết định (nhà cung cấp, model local) nên không thăm dò, và lỗi mạng giữa run không vào chờ mạng; muốn có thì đặt địa chỉ ở `network_probe_urls` (khoá là tên CLI, vd `Codex`).
- Lệnh lấy từ agentclientprotocol.com và docs Qwen Code (20/12/2026); chưa chạy thử với 4 CLI thật (Codex, Gemini CLI, opencode, Qwen Code), test dùng CLI giả `tests/fake_cli_agent.py`.
