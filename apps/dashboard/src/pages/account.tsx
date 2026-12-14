import { AlertPreferencesCard } from "@/components/account/alert-preferences-card";
import { TelegramCard } from "@/components/account/telegram-card";
import { PageHeader } from "@/components/common/page-header";

export function AccountPage() {
  return (
    <div className="mx-auto grid w-full max-w-3xl gap-6">
      <PageHeader title="Account" description="Where Haltwatch reaches you, and what it tells you." />
      <TelegramCard />
      <AlertPreferencesCard />
    </div>
  );
}
