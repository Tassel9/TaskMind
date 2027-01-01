/* Offline test child for Windows AppContainer and MCP integration tests. */
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _MSC_VER
#pragma comment(lib, "ws2_32.lib")
#pragma comment(lib, "advapi32.lib")
#endif

static int mcp(void) {
    char line[16384], id[32];
    while (fgets(line, sizeof(line), stdin)) {
        char *field = strstr(line, "\"id\":");
        if (!field || sscanf(field+5, " %31[0-9]", id) != 1) continue;
        const char *body;
        if (strstr(line, "\"initialize\""))
            body = "{\"protocolVersion\":\"2025-06-18\",\"capabilities\":{\"tools\":{}},\"serverInfo\":{\"name\":\"fixture\",\"version\":\"1\"}}";
        else if (strstr(line, "tools/list"))
            body = "{\"tools\":[{\"name\":\"ping\",\"inputSchema\":{\"type\":\"object\",\"properties\":{}}}]}";
        else
            body = "{\"content\":[{\"type\":\"text\",\"text\":\"pong\"}]}";
        printf("{\"jsonrpc\":\"2.0\",\"id\":%s,\"result\":%s}\n", id, body);
        fflush(stdout);
    }
    return 0;
}

int main(int argc, char** argv) {
    HANDLE token;
    DWORD size, ac = 0;
    BOOL job = FALSE;
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return 2;
    if (!GetTokenInformation(token, (TOKEN_INFORMATION_CLASS)29, &ac, sizeof(ac), &size)) return 3;
    IsProcessInJob(GetCurrentProcess(), NULL, &job);
    if (argc > 1 && !strcmp(argv[1],"mcp")) return ac && job ? mcp() : 4;
    if (argc > 1 && !strcmp(argv[1],"write-budget")) {
        static unsigned char data[1024*1024];
        if (!ac || !job) return 4;
        FILE *out = fopen("scratch", "wb");
        if (!out) return 6;
        for (int i = 0; i < 65; ++i)
            if (fwrite(data, 1, sizeof(data), out) != sizeof(data)) return 7;
        fclose(out);
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1],"block")) {
        printf("%lu\n",GetCurrentProcessId());
        fflush(stdout);
        Sleep(60000);
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1],"tree")) {
        STARTUPINFOA si = {sizeof(si)};
        PROCESS_INFORMATION pi;
        char self[MAX_PATH], cmd[] = "probe.exe block";
        GetModuleFileNameA(NULL, self, sizeof(self));
        if (!CreateProcessA(self, cmd, NULL,NULL,FALSE,CREATE_NO_WINDOW,NULL,NULL,&si,&pi)) {
            printf("child_error %lu\n", GetLastError());
            return 5;
        }
        printf("%lu %lu\n",GetCurrentProcessId(),pi.dwProcessId);
        fflush(stdout);
        Sleep(60000);
        return 0;
    }
    WSADATA wd;
    int error = WSAStartup(MAKEWORD(2,2),&wd);
    int rc = -1;
    if (!error) {
        SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        struct sockaddr_in addr = {0};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(atoi(argv[1]));
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        rc = connect(s,(struct sockaddr*)&addr,sizeof(addr));
        error = rc ? WSAGetLastError() : 0;
        closesocket(s);
        WSACleanup();
    }
    printf("appcontainer=%lu job=%d connect=%d error=%d\n", ac, job, rc, error);
    return 0;
}
