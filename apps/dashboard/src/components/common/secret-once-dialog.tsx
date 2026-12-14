import { type ReactNode, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { copyText } from "@/lib/clipboard";

/**
 * Shows an API key or temporary password once. The parent owns the secret and must drop it
 * (and reset the mutation that returned it) in onClose, so it doesn't linger in memory.
 */
export function SecretOnceDialog({
  secret,
  title,
  description,
  children,
  onClose,
}: {
  secret: string | null;
  title: string;
  description?: ReactNode;
  children?: ReactNode;
  onClose: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const close = () => {
    setCopied(false);
    onClose();
  };
  return (
    <Dialog open={secret !== null} onOpenChange={(open) => !open && close()}>
      <DialogContent showCloseButton={false} className="sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description ?? "Copy it now and keep it somewhere safe."}</DialogDescription>
        </DialogHeader>
        <p className="text-sm font-medium">You won't see this again.</p>
        <div className="flex items-center gap-2">
          <code
            data-testid="secret-value"
            className="flex-1 break-all rounded-md bg-muted px-3 py-2 font-mono text-sm"
          >
            {secret}
          </code>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={async () => {
              if (secret && (await copyText(secret))) setCopied(true);
            }}
          >
            {copied ? "Copied" : "Copy"}
          </Button>
        </div>
        {children}
        <DialogFooter>
          <Button type="button" onClick={close}>
            Done
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
