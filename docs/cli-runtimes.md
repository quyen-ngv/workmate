# Chạy actor qua CLI (ACP)

Actor có model `<tiền tố>` hoặc `<tiền tố>:<model>` chạy qua CLI của tiền tố đó, bằng một runtime ACP chung (`src/minions/runtimes/acp.py`). Hồ sơ từng CLI (lệnh, cờ, lệnh cài, lệnh đăng nhập) nằm ở `src/minions/domain/cli_agents.py`; CLI đổi cờ ở bản sau thì chỉ sửa hồ sơ.

| CLI | Tiền tố model | Lệnh office chạy | Gate | MCP (office tools) | Usage | Resume | Lệnh kiểm đăng nhập |
|---|---|---|---|---|---|---|---|
| Kiro | `kiro` | `kiro-cli acp --agent-engine=v3 --auth-method=cli` | Có: file, lệnh, quyền đều qua ToolGate | Có | Credits; token khi CLI báo | Có (`session/load`) | `kiro-cli whoami` |
| Codex | `codex` | `codex-acp -c model="<model>"` | Không: Codex tự áp patch trong sandbox → chạy `sandbox_mode="workspace-write"`, run ghi "không chặn được tool" | Có | Token khi CLI báo; cost ước tính theo bảng giá, không có giá → "không đo được" | Có khi CLI báo `loadSession` | `codex login status` |
| Gemini CLI | `gemini-cli` | `gemini --acp --model <model>` | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → vẫn khởi run, lỗi auth giữa run → chờ đăng nhập |
| opencode | `opencode` | `opencode acp` (model đặt bằng `session/set_model`; `OPENCODE_PERMISSION` bắt mọi sửa file/lệnh phải xin quyền) | Có | Có | Như Codex | Có khi CLI báo `loadSession` | `opencode auth list` |
| Qwen Code | `qwen-code` | `qwen --acp --model <model>` | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → như Gemini CLI |
| Copilot CLI | `copilot` | `copilot --acp --stdio --model <model>` | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → như Gemini CLI |
| Goose | `goose` | `goose acp` với `GOOSE_MODE=approve` (mọi tool xin quyền, nên gate quyết) | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → như Gemini CLI |
| Kimi CLI | `kimi-cli` | `kimi acp` (model đặt bằng `session/set_model`) | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → như Gemini CLI |
| Mistral Vibe | `mistral-vibe` | `vibe-acp` (model đặt bằng `session/set_model`) | Có | Có | Như Codex | Có khi CLI báo `loadSession` | Không có → như Gemini CLI |

Trạng thái từng CLI (chưa cài / chưa đăng nhập / sẵn sàng / không kiểm được đăng nhập) hiện ở Kết nối › Model AI, có nút Kiểm tra (`GET /api/setup/clis?prefix=<tiền tố>`). Bốn tiền tố mới (`copilot`, `goose`, `kimi-cli`, `mistral-vibe`) không còn dùng được làm id kết nối nhà cung cấp; kết nối cũ trùng tên phải đổi id.

Không có hồ sơ (AO-101): Aider và Cursor CLI không có chế độ ACP; chế độ không tương tác của chúng tự sửa file và chạy lệnh, không xin quyền từng tool, nên không đi qua gate của office được.

- Máy chưa cài CLI: không khởi run; ticket chờ như chờ đăng nhập (comment có lệnh cài + lệnh đăng nhập), kiểm lại mỗi `network_probe_s` giây, quá 24 giờ → in_review.
- Usage không báo token → token và cost hiện "không đo được", không hiện 0.
- Mạng: chỉ Kiro có địa chỉ API cố định để thăm dò trước run và khi chờ mạng. 4 CLI còn lại gọi nơi do cấu hình của chúng quyết định (nhà cung cấp, model local) nên không thăm dò, và lỗi mạng giữa run không vào chờ mạng; muốn có thì đặt địa chỉ ở `network_probe_urls` (khoá là tên CLI, vd `Codex`).
- Lệnh lấy từ agentclientprotocol.com và docs của từng CLI (20/12/2026); chưa chạy thử với 8 CLI thật (Codex, Gemini CLI, opencode, Qwen Code, Copilot CLI, Goose, Kimi CLI, Mistral Vibe), test dùng CLI giả `tests/fake_cli_agent.py`.
