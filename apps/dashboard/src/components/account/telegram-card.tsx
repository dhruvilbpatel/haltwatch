import { useEffect, useState } from "react";
import { toast } from "sonner";
import {
  useChannels,
  useCreateLinkCode,
  useSendTestMessage,
  useUnlinkChannel,
  useUpdateChannel,
} from "@/api/queries/channels";
import type { BotStatus, LinkCode } from "@/api/types";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { QueryError } from "@/components/common/query-error";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { showError } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { LinkCodePanel } from "./link-code-panel";

export function botLine(bot: BotStatus): string {
  if (bot.state === "off") {
    return "Telegram isn't configured on this server (set HALTWATCH_TELEGRAM_BOT_TOKEN)";
  }
  if (bot.state === "conflict")
    return bot.detail ?? "Another Haltwatch is polling this bot";
  if (bot.state === "unauthorized") return "The bot token was rejected";
  if (bot.state === "polling" && !bot.responding) {
    return "The bot isn't responding; check the worker";
  }
  if (bot.state === "polling")
    return `Connected as @${bot.bot_username ?? "bot"}`;
  if (bot.state === "starting") return "The bot is starting";
  return bot.detail ?? "The bot can't reach Telegram right now";
}

export function TelegramCard() {
  const [code, setCode] = useState<LinkCode | null>(null);
  const [confirmUnlink, setConfirmUnlink] = useState(false);
  const channels = useChannels({ pollWhileLinking: code !== null });
  const createCode = useCreateLinkCode();
  const update = useUpdateChannel();
  const unlink = useUnlinkChannel();
  const test = useSendTestMessage();

  // Once a channel appears, or the same chat is linked again in place (same id, new
  // verified_at), the code has done its job; don't leave the panel behind.
  const linkedChannel = channels.data?.channels[0];
  const linkedKey = linkedChannel
    ? `${linkedChannel.id}:${linkedChannel.verified_at ?? ""}`
    : null;
  useEffect(() => {
    if (linkedKey) setCode(null);
  }, [linkedKey]);

  if (channels.isPending) return <Skeleton className="h-48" />;
  if (channels.isError) {
    return (
      <QueryError
        error={channels.error}
        onRetry={() => void channels.refetch()}
      />
    );
  }
  const { bot } = channels.data;
  const linked = channels.data.channels[0];
  const canLink = bot.responding && bot.bot_username !== null;
  const makeCode = () =>
    createCode.mutate(undefined, { onSuccess: setCode, onError: showError });

  return (
    <Card>
      <CardHeader>
        <CardTitle>Telegram</CardTitle>
        <CardDescription>{botLine(bot)}</CardDescription>
      </CardHeader>
      <CardContent className="grid gap-4">
        {linked ? (
          <>
            <p className="text-sm">
              Linked as {linked.label ?? "your Telegram account"}
              {linked.verified_at
                ? ` since ${formatDateTime(linked.verified_at)}`
                : ""}
            </p>
            {linked.delivery_error && (
              <Alert>
                <AlertDescription className="grid gap-2">
                  <span>
                    Telegram can't reach you: you blocked the bot, or the bot
                    changed. Unblock it, or link again.
                  </span>
                  <div>
                    <Button
                      type="button"
                      variant="outline"
                      disabled={!canLink}
                      onClick={makeCode}
                    >
                      Link again
                    </Button>
                  </div>
                </AlertDescription>
              </Alert>
            )}
            {code && <LinkCodePanel code={code} onNewCode={makeCode} />}
            <div className="flex items-center gap-3">
              <Switch
                id="pause-alerts"
                aria-label="Pause all alerts"
                checked={!linked.enabled}
                disabled={update.isPending}
                onCheckedChange={(paused) =>
                  update.mutate(
                    { id: linked.id, enabled: !paused },
                    { onError: showError },
                  )
                }
              />
              <Label htmlFor="pause-alerts">Pause all alerts</Label>
            </div>
            {!linked.enabled && (
              <p className="text-sm text-muted-foreground">
                Alerts are paused; incidents still show here.
              </p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                variant="outline"
                disabled={!bot.responding || test.isPending}
                onClick={() =>
                  test.mutate(linked.id, {
                    onSuccess: () => toast.success("Test message queued"),
                    onError: showError,
                  })
                }
              >
                Send test message
              </Button>
              <Button
                type="button"
                variant="outline"
                onClick={() => setConfirmUnlink(true)}
              >
                Unlink
              </Button>
            </div>
            <ConfirmDialog
              open={confirmUnlink}
              onOpenChange={setConfirmUnlink}
              title="Unlink Telegram?"
              description="You'll stop getting alerts and buttons in Telegram."
              confirmLabel="Unlink Telegram"
              destructive
              pending={unlink.isPending}
              onConfirm={() =>
                unlink.mutate(linked.id, {
                  onSuccess: () => {
                    setConfirmUnlink(false);
                    setCode(null);
                    toast.success("Telegram unlinked");
                  },
                  onError: showError,
                })
              }
            />
          </>
        ) : (
          <>
            <p className="text-sm text-muted-foreground">
              Get alerts with Pause, Resume and Kill buttons on your phone.
            </p>
            {code ? (
              <LinkCodePanel code={code} onNewCode={makeCode} />
            ) : (
              <div>
                <Button
                  type="button"
                  disabled={!canLink || createCode.isPending}
                  onClick={makeCode}
                >
                  Link Telegram
                </Button>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
