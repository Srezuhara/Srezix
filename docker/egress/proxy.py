"""
The only way out for the containers that download packages.

A CONNECT proxy that opens connections to the package registries and refuses
everything else. It never sees inside a connection: TLS runs end to end between
pip or npm and the registry. Standard library only.
"""
import asyncio
import sys

ALLOWED = {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org"}
PORT = 8080


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def handle(reader, writer):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
        method, target, _ = head.split(b"\r\n", 1)[0].decode("ascii").split(" ", 2)
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or host.lower() not in ALLOWED or port != "443":
            print("refused", method[:10], target[:100].encode("unicode_escape").decode(),
                  flush=True)
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(host, 443), 20)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
    except (OSError, ValueError, EOFError, asyncio.TimeoutError,
            asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", PORT, limit=16384)
    print("egress proxy ready:", ", ".join(sorted(ALLOWED)), flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
