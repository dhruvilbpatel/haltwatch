import { z } from "zod";

// Zod probes once whether `new Function` is allowed, to compile faster parsers. The server's
// Content-Security-Policy (default-src 'self', no 'unsafe-eval') blocks it, and the browser
// logs that as a console error on every page. Our schemas are small: skip the probe.
z.config({ jitless: true });
