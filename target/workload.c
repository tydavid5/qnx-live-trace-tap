/* workload.c - demo workload for Live Trace Tap.
 *
 * A small POSIX program that generates real QNX kernel-trace traffic:
 * several worker threads at different SCHED_FIFO priorities that take
 * a shared mutex, plus one "hog" thread that occasionally holds the
 * mutex longer, so some workers wait and their THREADY -> THRUNNING
 * dispatch delays grow. That is exactly what Live Trace Tap measures.
 *
 * Build on the QNX target (once the SDP is installed):
 *   qcc -o workload workload.c
 *
 * Run it while tracing is on (see start-trace.sh), for example:
 *   ./workload 30        # run for 30 seconds
 *
 * STATUS: NOT COMPILED, NOT RUN. Written from POSIX only, no QNX
 * headers, but it has never been built against the QNX toolchain
 * because the SDP is not installed yet. Do not claim it works until
 * the SDP install and the QEMU run in spec.md are done.
 */

#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define N_WORKERS 4

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static volatile int g_stop = 0;

static void short_busy_wait(void)
{
    /* About 200 us of work, enough to show up as a real dispatch. */
    struct timespec ts = {0, 200 * 1000};
    nanosleep(&ts, NULL);
}

static void *worker(void *arg)
{
    long id = (long)arg;
    unsigned long rounds = 0;
    while (!g_stop) {
        pthread_mutex_lock(&g_lock);
        short_busy_wait();
        pthread_mutex_unlock(&g_lock);
        rounds++;
        /* Yield the CPU so the scheduler has something to decide. */
        struct timespec ts = {0, (1000 + id * 500) * 1000};
        nanosleep(&ts, NULL);
    }
    printf("worker %ld: %lu rounds\n", id, rounds);
    return NULL;
}

static void *hog(void *arg)
{
    (void)arg;
    while (!g_stop) {
        pthread_mutex_lock(&g_lock);
        /* Hold the mutex for ~5 ms, long enough to delay a waiter. */
        struct timespec ts = {0, 5 * 1000 * 1000};
        nanosleep(&ts, NULL);
        pthread_mutex_unlock(&g_lock);
        struct timespec idle = {0, 40 * 1000 * 1000};
        nanosleep(&idle, NULL);
    }
    return NULL;
}

int main(int argc, char **argv)
{
    int seconds = argc > 1 ? atoi(argv[1]) : 30;
    pthread_t workers[N_WORKERS];
    pthread_t hog_thread;
    /* Priorities 10, 20, 30, 40: the higher-priority workers should
     * be dispatched first, the lower ones wait longer when the hog
     * holds the mutex. */
    int priorities[N_WORKERS] = {10, 20, 30, 40};

    for (int i = 0; i < N_WORKERS; i++) {
        pthread_attr_t attr;
        struct sched_param param;
        pthread_attr_init(&attr);
        pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
        param.sched_priority = priorities[i];
        pthread_attr_setschedparam(&attr, &param);
        pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
        int rc = pthread_create(&workers[i], &attr, worker,
                              (void *)(long)i);
        if (rc != 0) {
            fprintf(stderr, "worker %d: pthread_create failed: %s\n",
                    i, strerror(rc));
            return 1;
        }
        pthread_attr_destroy(&attr);
    }
    if (pthread_create(&hog_thread, NULL, hog, NULL) != 0) {
        fprintf(stderr, "hog: pthread_create failed\n");
        return 1;
    }

    printf("workload: %d workers + hog, running %d seconds\n",
           N_WORKERS, seconds);
    sleep(seconds);
    g_stop = 1;

    for (int i = 0; i < N_WORKERS; i++) {
        pthread_join(workers[i], NULL);
    }
    pthread_join(hog_thread, NULL);
    printf("workload: done\n");
    return 0;
}
