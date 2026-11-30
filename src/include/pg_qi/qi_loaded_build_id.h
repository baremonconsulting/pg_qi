/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_LOADED_BUILD_ID_H
#define PG_QI_LOADED_BUILD_ID_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define QI_BUILD_ID_CAPACITY 129

#if defined(__linux__) && defined(__ELF__)
#include <link.h>

typedef struct QiBuildIdSearch
{
    uintptr_t address;
    char *output;
} QiBuildIdSearch;

static bool
qi_build_id_load_range(const struct dl_phdr_info *image, uintptr_t address, size_t length)
{
    size_t i;

    for (i = 0; i < image->dlpi_phnum; i++)
    {
        const ElfW(Phdr) *segment = &image->dlpi_phdr[i];
        uintptr_t start = image->dlpi_addr + segment->p_vaddr;

        if (segment->p_type == PT_LOAD && (segment->p_flags & PF_R) &&
            address >= start && address - start <= segment->p_memsz &&
            length <= segment->p_memsz - (address - start))
            return true;
    }
    return false;
}

static size_t
qi_build_id_aligned(size_t bytes)
{
    return (bytes + 3) & ~(size_t) 3;
}

static int
qi_build_id_visit(struct dl_phdr_info *image, size_t image_size, void *data)
{
    static const char hex[] = "0123456789abcdef";
    QiBuildIdSearch *search = (QiBuildIdSearch *) data;
    size_t i;

    (void) image_size;
    if (!qi_build_id_load_range(image, search->address, 1))
        return 0;

    for (i = 0; i < image->dlpi_phnum; i++)
    {
        const ElfW(Phdr) *segment = &image->dlpi_phdr[i];
        uintptr_t address = image->dlpi_addr + segment->p_vaddr;
        const unsigned char *note;
        size_t remaining;

        if (segment->p_type != PT_NOTE ||
            !qi_build_id_load_range(image, address, segment->p_filesz))
            continue;
        note = (const unsigned char *) address;
        remaining = segment->p_filesz;
        while (remaining >= sizeof(ElfW(Nhdr)))
        {
            ElfW(Nhdr) header;
            size_t name_bytes;
            size_t id_bytes;
            size_t byte;

            memcpy(&header, note, sizeof(header));
            note += sizeof(header);
            remaining -= sizeof(header);
            if (header.n_namesz > remaining || header.n_descsz > remaining)
                break;
            name_bytes = qi_build_id_aligned(header.n_namesz);
            id_bytes = qi_build_id_aligned(header.n_descsz);
            if (name_bytes > remaining || id_bytes > remaining - name_bytes)
                break;
            if (header.n_type == NT_GNU_BUILD_ID && header.n_namesz == 4 &&
                memcmp(note, "GNU", 4) == 0 &&
                header.n_descsz > 0 && header.n_descsz <= (QI_BUILD_ID_CAPACITY - 1) / 2)
            {
                const unsigned char *id = note + name_bytes;

                for (byte = 0; byte < header.n_descsz; byte++)
                {
                    search->output[2 * byte] = hex[id[byte] >> 4];
                    search->output[2 * byte + 1] = hex[id[byte] & 15];
                }
                search->output[2 * byte] = '\0';
                return 1;
            }
            note += name_bytes + id_bytes;
            remaining -= name_bytes + id_bytes;
        }
    }
    return 1;
}

#endif

static bool
qi_loaded_build_id(const void *symbol, char output[QI_BUILD_ID_CAPACITY])
{
#if defined(__linux__) && defined(__ELF__)
    QiBuildIdSearch search = {(uintptr_t) symbol, output};

    output[0] = '\0';
    dl_iterate_phdr(qi_build_id_visit, &search);
#else
    (void) symbol;
    output[0] = '\0';
#endif
    return output[0] != '\0';
}

#endif
