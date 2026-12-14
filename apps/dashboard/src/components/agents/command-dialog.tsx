import { TriangleAlertIcon } from "lucide-react";
import { useId, useState } from "react";
import type { CommandType } from "@/api/types";
import { Alert, AlertDescription } from "@/components/ui/alert";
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

const COPY: Record<CommandType, { title: string; description: string; confirm: string }> = {
  pause: {
    title: "Pause this agent?",
    description: "It waits at its next model or tool call until you resume or kill it.",
    confirm: "Pause agent",
  },
  resume: {
    title: "Resume this agent?",
    description: "It carries on from where it waited.",
    confirm: "Resume agent",
  },
  kill: {
    title: "Kill this agent?",
    description:
      "Its current run is stopped, and it refuses every model and tool call until you resume it.",
    confirm: "Kill agent",
  },
};

export function CommandDialog({
  type,
  warning,
  pending,
  onConfirm,
  onClose,
}: {
  type: CommandType | null;
  warning?: string;
  pending: boolean;
  onConfirm: (reason: string) => void;
  onClose: () => void;
}) {
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const copy = type ? COPY[type] : null;
  const close = () => {
    setReason("");
    onClose();
  };
  return (
    <Dialog open={type !== null} onOpenChange={(open) => !open && close()}>
      <DialogContent>
        {copy && (
          <>
            <DialogHeader>
              <DialogTitle>{copy.title}</DialogTitle>
              <DialogDescription>{copy.description}</DialogDescription>
            </DialogHeader>
            {warning && (
              <Alert>
                <TriangleAlertIcon />
                <AlertDescription>{warning}</AlertDescription>
              </Alert>
            )}
            <div className="grid gap-2">
              <Label htmlFor={reasonId}>Reason (optional)</Label>
              <Textarea
                id={reasonId}
                maxLength={500}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={close}>
                Cancel
              </Button>
              <Button
                type="button"
                variant={type === "kill" ? "destructive" : "default"}
                disabled={pending}
                onClick={() => {
                  onConfirm(reason.trim());
                  setReason("");
                }}
              >
                {copy.confirm}
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
