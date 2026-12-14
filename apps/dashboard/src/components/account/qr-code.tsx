import { useMemo } from "react";
import { encode } from "uqr";

/** A QR code drawn as SVG cells, so it is dark on light in both themes. */
export function QrCode({ value, size = 176 }: { value: string; size?: number }) {
  const qr = useMemo(() => encode(value, { ecc: "M", border: 4 }), [value]);
  const cells: string[] = [];
  qr.data.forEach((row, y) =>
    row.forEach((on, x) => {
      if (on) cells.push(`M${x} ${y}h1v1h-1z`);
    }),
  );
  return (
    <svg
      role="img"
      aria-label={`QR code for ${value}`}
      width={size}
      height={size}
      viewBox={`0 0 ${qr.size} ${qr.size}`}
      className="rounded-md bg-qr-light text-qr-dark"
      shapeRendering="crispEdges"
    >
      <path d={cells.join("")} fill="currentColor" />
    </svg>
  );
}
