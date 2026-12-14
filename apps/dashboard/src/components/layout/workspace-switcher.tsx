import { useRouter } from "@tanstack/react-router";
import type { Membership } from "@/api/types";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";

export function WorkspaceSwitcher({
  workspaces,
  currentId,
  onNavigate,
}: {
  workspaces: Membership[];
  currentId: string | null;
  onNavigate?: () => void;
}) {
  const router = useRouter();
  const known = workspaces.some((w) => w.id === currentId);
  return (
    <div className="grid gap-1.5 px-2">
      <Label htmlFor="workspace-switcher" className="text-xs text-muted-foreground">
        Workspace
      </Label>
      <NativeSelect
        id="workspace-switcher"
        value={known && currentId ? currentId : ""}
        onChange={(event) => {
          if (!event.target.value) return;
          router.history.push(`/w/${event.target.value}/agents`);
          onNavigate?.();
        }}
      >
        {!known && <option value="">Choose a workspace…</option>}
        {workspaces.map((workspace) => (
          <option key={workspace.id} value={workspace.id}>
            {workspace.name} · {workspace.role === "owner" ? "owner" : "viewer"}
          </option>
        ))}
      </NativeSelect>
    </div>
  );
}
