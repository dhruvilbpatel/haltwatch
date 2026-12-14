import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";

const LIMIT = 200;

export function DenyDialog({
  open,
  onOpenChange,
  onDeny,
  pending,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDeny: (reason: string) => void;
  pending: boolean;
}) {
  const [reason, setReason] = useState("");
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Deny this tool call?</DialogTitle>
          <DialogDescription>The agent receives this reason.</DialogDescription>
        </DialogHeader>
        <div className="grid gap-2">
          <Label htmlFor="deny-reason">Reason (optional)</Label>
          <Textarea
            id="deny-reason"
            maxLength={LIMIT}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
          />
          <p className="text-right text-xs text-muted-foreground">
            {reason.length}/{LIMIT}
          </p>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button variant="destructive" disabled={pending} onClick={() => onDeny(reason.trim())}>
            Deny tool call
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
