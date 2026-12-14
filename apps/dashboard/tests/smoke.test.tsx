import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { cn } from "@/lib/utils";

test("cn merges tailwind classes", () => {
  const hidden = Boolean(0);
  expect(cn("px-2 py-1", hidden && "hidden", "px-4")).toBe("py-1 px-4");
});

test("buttons and badges render", () => {
  render(
    <>
      <Button variant="outline">Save</Button>
      <Badge variant="secondary">owner</Badge>
    </>,
  );
  expect(screen.getByRole("button", { name: "Save" })).toHaveAttribute("data-slot", "button");
  expect(screen.getByText("owner")).toBeInTheDocument();
});

test("a dialog opens from its trigger", async () => {
  const user = userEvent.setup();
  render(
    <Dialog>
      <DialogTrigger>Open</DialogTrigger>
      <DialogContent>
        <DialogTitle>Hello</DialogTitle>
        <DialogDescription>World</DialogDescription>
      </DialogContent>
    </Dialog>,
  );
  await user.click(screen.getByRole("button", { name: "Open" }));
  expect(await screen.findByRole("dialog", { name: "Hello" })).toBeInTheDocument();
});
