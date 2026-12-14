import { useEffect, useState } from "react";
import type { LinkCode } from "@/api/types";
import { Button } from "@/components/ui/button";
import { copyText } from "@/lib/clipboard";
import { QrCode } from "./qr-code";

function remaining(expiresAt: string, now: number): number {
  return Math.max(0, Math.floor((Date.parse(expiresAt) - now) / 1000));
}

export function LinkCodePanel({ code, onNewCode }: { code: LinkCode; onNewCode: () => void }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const left = remaining(code.expires_at, now);
  if (left === 0) {
    return (
      <div className="grid gap-2">
        <p className="text-sm" role="status" aria-live="polite">
          This code expired.
        </p>
        <div>
          <Button type="button" onClick={onNewCode}>
            Make a new code
          </Button>
        </div>
      </div>
    );
  }
  const minutes = Math.floor(left / 60);
  const seconds = String(left % 60).padStart(2, "0");
  return (
    <div className="grid gap-4 sm:grid-cols-[auto_1fr] sm:items-center">
      <QrCode value={code.deep_link} />
      <div className="grid gap-3">
        <p className="text-sm text-muted-foreground">
          Scan the QR code with your phone, or open the link and press Start. You can also send
          this code to the bot.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <code className="rounded-md bg-muted px-3 py-2 font-mono text-2xl tracking-widest">
            {code.code}
          </code>
          <Button type="button" variant="outline" size="sm" onClick={() => void copyText(code.code)}>
            Copy code
          </Button>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button asChild>
            <a href={code.deep_link} target="_blank" rel="noreferrer">
              Open in Telegram
            </a>
          </Button>
          <span className="text-sm text-muted-foreground">
            Expires in {minutes}:{seconds}
          </span>
        </div>
      </div>
    </div>
  );
}
