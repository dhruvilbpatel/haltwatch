import { useAlertPreferences, useUpdateAlertPreference } from "@/api/queries/alert-preferences";
import { useChannels } from "@/api/queries/channels";
import { type AlertPreference, PREFERENCE_KEYS, type PreferenceKey } from "@/api/types";
import { QueryError } from "@/components/common/query-error";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { showError } from "@/lib/errors";

export function AlertPreferencesCard() {
  const prefs = useAlertPreferences();
  const channels = useChannels();
  const save = useUpdateAlertPreference();
  if (prefs.isPending) return <Skeleton className="h-48" />;
  if (prefs.isError) return <QueryError error={prefs.error} onRetry={() => void prefs.refetch()} />;
  const linked = (channels.data?.channels.length ?? 0) > 0;

  const change = (
    row: AlertPreference,
    next: Partial<Pick<AlertPreference, "enabled" | "muted_types">>,
  ) => {
    const muted = (next.muted_types ?? row.muted_types)
      .slice()
      .sort((a, b) => PREFERENCE_KEYS.indexOf(a) - PREFERENCE_KEYS.indexOf(b));
    save.mutate(
      {
        workspaceId: row.workspace.id,
        enabled: next.enabled ?? row.enabled,
        muted_types: muted,
      },
      { onError: showError },
    );
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>Alert preferences</CardTitle>
        <CardDescription>Which incidents reach you, per workspace.</CardDescription>
      </CardHeader>
      <CardContent className="grid gap-6">
        {!linked && (
          <p className="text-sm text-muted-foreground">Link Telegram above to receive these.</p>
        )}
        {prefs.data.workspaces.map((row) => {
          const readOnly = !row.receives;
          const name = row.workspace.name;
          return (
            <fieldset
              key={row.workspace.id}
              className="grid gap-3"
              disabled={readOnly || save.isPending}
            >
              <legend className="flex items-center gap-3 font-medium">
                {name}
                <Switch
                  aria-label={`Alerts for ${name}`}
                  checked={row.enabled}
                  disabled={readOnly || save.isPending}
                  onCheckedChange={(enabled) => change(row, { enabled })}
                />
              </legend>
              {readOnly && <p className="text-sm text-muted-foreground">Only owners get alerts</p>}
              <div className="grid gap-2 sm:grid-cols-2">
                {prefs.data.types.map((type) => {
                  const id = `${row.workspace.id}-${type.key}`;
                  const on = !row.muted_types.includes(type.key);
                  return (
                    <div key={type.key} className="flex items-center gap-2">
                      <Checkbox
                        id={id}
                        aria-label={`${name}: ${type.label}`}
                        checked={on}
                        disabled={readOnly || !row.enabled || save.isPending}
                        onCheckedChange={(checked) => {
                          const muted: PreferenceKey[] = checked
                            ? row.muted_types.filter((k) => k !== type.key)
                            : [...row.muted_types, type.key];
                          change(row, { muted_types: muted });
                        }}
                      />
                      <Label htmlFor={id}>{type.label}</Label>
                    </div>
                  );
                })}
              </div>
            </fieldset>
          );
        })}
      </CardContent>
    </Card>
  );
}
