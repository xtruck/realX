#include "reader.h"
// Compiles reader.h on its own, to catch mistakes before the media source exists.
int realx_reader_check() { realx::PipeReader r; realx::Header h{}; std::vector<uint8_t> v; return r.ReadFrame(h, v) ? 1 : 0; }
