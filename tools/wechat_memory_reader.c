/*
 * 把 WeChat 进程的可读写内存流式输出给 wechat_memory_scan.py。
 *
 * 用 task_for_pid + mach_vm_read_overwrite 直接读，不挂调试器，微信不会暂停。
 * 二进制的 stdout 帧（小端 u32）：
 *   tag 0: 区域开始，len = 区域字节数
 *   tag 1: 数据，len = 字节数，后跟原始内存
 *   tag 2: 读取空洞，len = 跳过的字节数
 */

#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>

static int write_all(int fd, const void *buf, size_t len) {
    const char *p = buf;
    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

static int emit(int fd, uint32_t tag, const void *data, uint32_t len) {
    uint32_t head[2] = {tag, len};
    if (write_all(fd, head, sizeof head)) {
        return -1;
    }
    if (data && len && write_all(fd, data, len)) {
        return -1;
    }
    return 0;
}

struct scan_ctx {
    mach_port_t task;
    unsigned char *buf;
    size_t chunk;
    size_t limit;
    unsigned long long regions;
    unsigned long long total;
};

static int scan_level(struct scan_ctx *ctx, mach_vm_address_t from,
                      mach_vm_address_t limit, natural_t depth) {
    mach_vm_address_t addr = from;
    while (addr < limit) {
        mach_vm_size_t size = 0;
        vm_region_submap_info_data_64_t info;
        mach_msg_type_number_t count = VM_REGION_SUBMAP_INFO_COUNT_64;
        natural_t d = depth;
        kern_return_t kr = mach_vm_region_recurse(
            ctx->task, &addr, &size, &d, (vm_region_info_t)&info, &count);
        if (kr != KERN_SUCCESS || size == 0) {
            break;
        }
        if (info.is_submap) {
            if (scan_level(ctx, addr, addr + size, depth + 1)) {
                return -1;
            }
        } else if ((info.protection & VM_PROT_READ) &&
                   (info.protection & VM_PROT_WRITE) &&
                   size < (512ULL << 20) && (!ctx->limit || size <= ctx->limit)) {
            ctx->regions++;
            if (emit(1, 0, NULL, (uint32_t)size)) {
                return -1;
            }
            mach_vm_address_t cur = addr, end = addr + size;
            while (cur < end) {
                size_t n = (size_t)((end - cur) < ctx->chunk ? (end - cur) : ctx->chunk);
                mach_vm_size_t got = 0;
                kr = mach_vm_read_overwrite(ctx->task, cur, n,
                                            (mach_vm_address_t)ctx->buf, &got);
                if (kr != KERN_SUCCESS || got == 0) {
                    if (emit(1, 2, NULL, (uint32_t)n)) {
                        return -1;
                    }
                    cur += n;
                    continue;
                }
                if (emit(1, 1, ctx->buf, (uint32_t)got)) {
                    return -1;
                }
                ctx->total += got;
                cur += got;
            }
        }
        addr += size;
    }
    return 0;
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    if (argc < 2 || argc > 3) {
        fprintf(stderr, "usage: %s pid [max_region_mb]\n", argv[0]);
        return 64;
    }
    int pid = atoi(argv[1]);
    long limit_mb = argc > 2 ? atol(argv[2]) : 16;
    struct scan_ctx ctx = {
        .task = MACH_PORT_NULL,
        .chunk = 4 * 1024 * 1024,
        .limit = limit_mb > 0 ? (size_t)limit_mb * 1024 * 1024 : 0,
    };
    kern_return_t kr = task_for_pid(mach_task_self(), pid, &ctx.task);
    if (kr != KERN_SUCCESS) {
        fprintf(stderr, "task_for_pid(%d) 失败：%d\n", pid, kr);
        return 2;
    }
    ctx.buf = malloc(ctx.chunk);
    if (!ctx.buf) {
        fprintf(stderr, "内存不足\n");
        return 1;
    }
    int rc = scan_level(&ctx, 0, ~(mach_vm_address_t)0, 0);
    free(ctx.buf);
    fprintf(stderr, "regions=%llu bytes=%llu\n", ctx.regions, ctx.total);
    if (rc) {
        return 1;
    }
    return ctx.total > 0 ? 0 : 3;
}
