/*
 * freertos_heap_config.c
 *
 * 1. 使用 heap_5 管理 AXI 和 DTCM/D2/D3 的剩余空间
 * 2. 提供 malloc/free/calloc/realloc 的 --wrap 包装，统一走 pvPortMalloc
 */

#include "FreeRTOS.h"
#include "task.h"
#include <stdint.h>
#include <string.h>
#include <errno.h>

extern uint8_t __freertos_heap_dtcm_start;
extern uint8_t __freertos_heap_dtcm_end;
extern uint8_t __freertos_heap_axi_start;
extern uint8_t __freertos_heap_axi_end;
extern uint8_t __freertos_heap_ram2_start;
extern uint8_t __freertos_heap_ram2_end;
extern uint8_t __freertos_heap_ram3_start;
extern uint8_t __freertos_heap_ram3_end;

static size_t heap_region_size(const uint8_t *start, const uint8_t *end)
{
    return (size_t)((uintptr_t)end - (uintptr_t)start);
}

void vApplicationHeapInit(void)
{
#if MEMORY_TRIM_ENABLED
    HeapRegion_t regions[] = {
        { &__freertos_heap_dtcm_start,
          heap_region_size(&__freertos_heap_dtcm_start, &__freertos_heap_dtcm_end) },
        { &__freertos_heap_axi_start,
          heap_region_size(&__freertos_heap_axi_start, &__freertos_heap_axi_end) },
        { &__freertos_heap_ram2_start,
          heap_region_size(&__freertos_heap_ram2_start, &__freertos_heap_ram2_end) },
        { &__freertos_heap_ram3_start,
          heap_region_size(&__freertos_heap_ram3_start, &__freertos_heap_ram3_end) },
        { NULL, 0U }
    };
#else
    HeapRegion_t regions[] = {
        { &__freertos_heap_axi_start,
          heap_region_size(&__freertos_heap_axi_start, &__freertos_heap_axi_end) },
        { NULL, 0U }
    };
#endif

    vPortDefineHeapRegions(regions);
}

/* ========================================================================
 *  2. --wrap 包装: 劫持 newlib 的 malloc/free/calloc/realloc
 *     链接器标志: -Wl,--wrap=malloc,--wrap=free,--wrap=calloc,--wrap=realloc
 *
 *     当代码调用 malloc() 时，链接器实际调用 __wrap_malloc()
 *     如果需要调原始 malloc，调用 __real_malloc() (我们不需要)
 * ======================================================================== */

typedef struct __attribute__((aligned(portBYTE_ALIGNMENT))) {
    size_t size;
    uint32_t magic;
} wrapped_alloc_header_t;

#define WRAPPED_ALLOC_MAGIC UINT32_C(0x46525448)

static void *wrapped_alloc(size_t size, BaseType_t clear)
{
    wrapped_alloc_header_t *header;

    if (size == 0U)
        return NULL;

    if (size > (SIZE_MAX - sizeof(*header))) {
        configASSERT(0);
        return NULL;
    }

    header = pvPortMalloc(sizeof(*header) + size);
    if (header == NULL) {
        configASSERT(header != NULL);
        return NULL;
    }

    header->size = size;
    header->magic = WRAPPED_ALLOC_MAGIC;
    if (clear)
        memset(header + 1, 0, size);

    return header + 1;
}

static wrapped_alloc_header_t *wrapped_header(void *ptr)
{
    return ((wrapped_alloc_header_t *)ptr) - 1;
}

/* Non-NULL token for zero-sized calloc requests; never pass it to heap_4. */
static uint8_t zero_size_calloc_token
    __attribute__((aligned(portBYTE_ALIGNMENT)));

void *__wrap_malloc(size_t size)
{
    return wrapped_alloc(size, pdFALSE);
}

void __wrap_free(void *ptr)
{
    if ((ptr == NULL) || (ptr == &zero_size_calloc_token)) {
        return;
    }

    wrapped_alloc_header_t *header = wrapped_header(ptr);
    if (header->magic != WRAPPED_ALLOC_MAGIC) {
        configASSERT(header->magic == WRAPPED_ALLOC_MAGIC);
        return;
    }

    header->magic = 0U;
    vPortFree(header);
}

void *__wrap_calloc(size_t nmemb, size_t size)
{
    if ((size != 0U) && (nmemb > (SIZE_MAX / size))) {
        configASSERT(0);
        return NULL;
    }

    size_t total = nmemb * size;
    if (total == 0) {
        return &zero_size_calloc_token;
    }

    return wrapped_alloc(total, pdTRUE);
}

void *__wrap_realloc(void *ptr, size_t size)
{
    wrapped_alloc_header_t *old_header;
    size_t copy_size;
    void *new_ptr;

    if ((ptr == NULL) || (ptr == &zero_size_calloc_token)) {
        return wrapped_alloc(size, pdFALSE);
    }
    if (size == 0) {
        __wrap_free(ptr);
        return NULL;
    }

    old_header = wrapped_header(ptr);
    if (old_header->magic != WRAPPED_ALLOC_MAGIC) {
        configASSERT(old_header->magic == WRAPPED_ALLOC_MAGIC);
        return NULL;
    }

    new_ptr = wrapped_alloc(size, pdFALSE);
    if (new_ptr == NULL)
        return NULL;

    copy_size = old_header->size < size ? old_header->size : size;
    memcpy(new_ptr, ptr, copy_size);
    __wrap_free(ptr);
    return new_ptr;
}

struct _reent;

void *__wrap__malloc_r(struct _reent *reent, size_t size)
{
    (void)reent;
    return __wrap_malloc(size);
}

void __wrap__free_r(struct _reent *reent, void *ptr)
{
    (void)reent;
    __wrap_free(ptr);
}

void *__wrap__calloc_r(struct _reent *reent, size_t nmemb, size_t size)
{
    (void)reent;
    return __wrap_calloc(nmemb, size);
}

void *__wrap__realloc_r(struct _reent *reent, void *ptr, size_t size)
{
    (void)reent;
    return __wrap_realloc(ptr, size);
}
