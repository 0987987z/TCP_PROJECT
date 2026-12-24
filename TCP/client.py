import socket
import threading
import sys
import os

SERVER_HOST = "127.0.0.1"
SERVER_PORT = 50001


def recv_loop(sock: socket.socket, state: dict):
    buffer = b""
    try:
        while state["alive"]:
            data = sock.recv(4096)
            if not data:
                if state["alive"]:
                    print("\n【系統】伺服器已斷線。")
                    state["alive"] = False
                break

            buffer += data
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line:
                    continue
                msg = line.decode("utf-8", errors="replace").rstrip("\r")
                if msg:
                    print(msg)
    except OSError:
        if state["alive"]:
            print("\n【系統】與伺服器的連線已中斷。")
            state["alive"] = False
    except Exception as e:
        if state["alive"]:
            print("\n【系統】接收執行緒發生錯誤：", e)
            state["alive"] = False


def send_line(sock: socket.socket, msg: str):
    if not msg.endswith("\n"):
        msg += "\n"
    sock.sendall(msg.encode("utf-8"))


def parse_args(argv):
    host = SERVER_HOST
    port = SERVER_PORT

    if len(argv) >= 2 and argv[1].strip():
        host = argv[1].strip()

    if len(argv) >= 3:
        try:
            port = int(argv[2])
            if not (1 <= port <= 65535):
                raise ValueError("埠號需介於 1 到 65535")
        except ValueError as e:
            print(f"【系統】無效的埠號 '{argv[2]}'（{e}），改用預設 {SERVER_PORT}。")
            port = SERVER_PORT

    return host, port


def main():
    host, port = parse_args(sys.argv)

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect((host, port))
        s.settimeout(None)  # 連線成功後改回阻塞模式，交由執行緒持續接收
    except Exception as e:
        print("【系統】連線失敗：", e)
        s.close()
        return

    state = {"alive": True}
    print(f"【系統】已連線到 {host}:{port}")
    print("【系統】提示：先輸入 HELLO <你的名字>，輸入 HELP 查看指令，輸入 QUIT 離開。")

    recv_thread = threading.Thread(target=recv_loop, args=(s, state), daemon=True)
    recv_thread.start()

    try:
        while state["alive"]:
            msg = input()
            if not state["alive"]:
                break
            cmd = msg.strip()
            if not cmd:
                continue
            send_line(s, cmd)
            if cmd.upper() == "QUIT":
                state["alive"] = False
                break
    except (KeyboardInterrupt, EOFError):
        state["alive"] = False
        try:
            send_line(s, "QUIT")
        except Exception:
            pass
    finally:
        state["alive"] = False
        try:
            s.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            s.close()
        except Exception:
            pass
        print("【系統】已離線。")
        # 若 input() 仍在等待輸入，使用 os._exit(0) 確保程式立即完整結束
        os._exit(0)


if __name__ == "__main__":
    main()