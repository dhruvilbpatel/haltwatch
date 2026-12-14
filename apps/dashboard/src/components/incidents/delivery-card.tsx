import type { Delivery } from "@/api/types";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

const STATUS: Record<Delivery["status"], string> = {
  pending: "Pending",
  sent: "Sent",
  failed: "Failed",
  skipped: "Skipped",
  digested: "In digest",
};
const KIND: Record<Delivery["kind"], string> = {
  alert: "Alert",
  reply: "Reply",
  digest: "Digest",
  test: "Test",
  system: "System",
  approval: "Approval",
};

export function DeliveryCard({
  deliveries,
  emptyText = "No messages for this incident.",
}: {
  deliveries: Delivery[];
  emptyText?: string;
}) {
  const now = useNow();
  return (
    <Card>
      <CardHeader>
        <CardTitle>Delivery</CardTitle>
      </CardHeader>
      <CardContent>
        {deliveries.length === 0 ? (
          <p className="text-sm text-muted-foreground">{emptyText}</p>
        ) : (
          <Table aria-label="Deliveries">
            <TableHeader>
              <TableRow>
                <TableHead>Recipient</TableHead>
                <TableHead>Message</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Attempts</TableHead>
                <TableHead>Sent</TableHead>
                <TableHead>Edited</TableHead>
                <TableHead>Last error</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {deliveries.map((d, i) => (
                <TableRow key={`${d.user_email}-${d.kind}-${i}`}>
                  <TableCell>{d.user_email}</TableCell>
                  <TableCell>{KIND[d.kind]}</TableCell>
                  <TableCell>{STATUS[d.status]}</TableCell>
                  <TableCell>{d.attempts}</TableCell>
                  <TableCell>{d.sent_at ? formatRelative(d.sent_at, now) : "—"}</TableCell>
                  <TableCell>{d.edited_at ? formatRelative(d.edited_at, now) : "—"}</TableCell>
                  <TableCell className="max-w-80 truncate">{d.last_error ?? "—"}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}
