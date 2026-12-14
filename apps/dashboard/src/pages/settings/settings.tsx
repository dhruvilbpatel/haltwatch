import { useMe } from "@/api/queries/auth";
import { useWorkspace } from "@/api/queries/workspaces";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SETTINGS_TABS, type SettingsTab } from "@/lib/routes";
import { ApiKeysTab } from "@/pages/settings/api-keys-tab";
import { ControlTab } from "@/pages/settings/control-tab";
import { GeneralTab } from "@/pages/settings/general-tab";
import { MembersTab } from "@/pages/settings/members-tab";

export { SETTINGS_TABS, type SettingsTab };

export function SettingsPage({
  workspaceId,
  tab,
  onTabChange,
}: {
  workspaceId: string;
  tab: SettingsTab;
  onTabChange: (tab: SettingsTab) => void;
}) {
  const workspace = useWorkspace(workspaceId);
  const me = useMe();
  if (workspace.isPending) return <Skeleton className="h-64 w-full" />;
  if (workspace.isError) {
    return <QueryError error={workspace.error} onRetry={() => void workspace.refetch()} />;
  }
  return (
    <div className="grid gap-6">
      <PageHeader title="Settings" description={workspace.data.name} />
      <Tabs value={tab} onValueChange={(value) => onTabChange(value as SettingsTab)}>
        <TabsList>
          <TabsTrigger value="general">General</TabsTrigger>
          <TabsTrigger value="keys">API keys</TabsTrigger>
          <TabsTrigger value="members">Members</TabsTrigger>
          <TabsTrigger value="control">Control</TabsTrigger>
        </TabsList>
        <TabsContent value="general">
          <GeneralTab workspace={workspace.data} />
        </TabsContent>
        <TabsContent value="keys">
          <ApiKeysTab workspaceId={workspaceId} canWrite={workspace.data.role === "owner"} />
        </TabsContent>
        <TabsContent value="members">
          <MembersTab
            workspaceId={workspaceId}
            isOrgOwner={me.data?.user.role === "owner"}
            currentUserId={me.data?.user.id ?? null}
          />
        </TabsContent>
        <TabsContent value="control">
          <ControlTab workspace={workspace.data} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
