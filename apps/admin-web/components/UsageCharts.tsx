"use client";

import {
  Bar, BarChart, CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";

import { formatBytes, formatNumber, shortDay } from "@searchsvc/shared/format";
import type { UsagePoint } from "@searchsvc/shared/types";

const COLORS = { uploads: "#2f6fdb", downloads: "#1f9d74", searches: "#c4791a", asks: "#8a4fd6" };

export function StorageChart({ points }: { points: UsagePoint[] }) {
  return (
    <ResponsiveContainer width="100%" height={240}>
      <LineChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--grid)" />
        <XAxis dataKey="day" tickFormatter={shortDay} minTickGap={24} />
        <YAxis tickFormatter={(v: number) => formatBytes(v, 0)} width={72} />
        <Tooltip formatter={(v: number) => formatBytes(v)} labelFormatter={(d: string) => d} />
        <Line type="monotone" dataKey="storage_bytes" name="Storage" stroke="#2f6fdb" dot={false} strokeWidth={2} />
      </LineChart>
    </ResponsiveContainer>
  );
}

export function ActivityChart({ points }: { points: UsagePoint[] }) {
  return (
    <ResponsiveContainer width="100%" height={260}>
      <BarChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--grid)" />
        <XAxis dataKey="day" tickFormatter={shortDay} minTickGap={24} />
        <YAxis tickFormatter={(v: number) => formatNumber(v)} width={48} allowDecimals={false} />
        <Tooltip formatter={(v: number) => formatNumber(v)} labelFormatter={(d: string) => d} />
        <Legend />
        {(Object.keys(COLORS) as (keyof typeof COLORS)[]).map((k) => (
          <Bar key={k} dataKey={k} name={k[0].toUpperCase() + k.slice(1)} stackId="a" fill={COLORS[k]} />
        ))}
      </BarChart>
    </ResponsiveContainer>
  );
}

export function TokensChart({ points }: { points: UsagePoint[] }) {
  return (
    <ResponsiveContainer width="100%" height={200}>
      <BarChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--grid)" />
        <XAxis dataKey="day" tickFormatter={shortDay} minTickGap={24} />
        <YAxis tickFormatter={(v: number) => formatNumber(v)} width={56} />
        <Tooltip formatter={(v: number) => formatNumber(v)} labelFormatter={(d: string) => d} />
        <Bar dataKey="llm_tokens" name="LLM tokens" fill="#8a4fd6" />
      </BarChart>
    </ResponsiveContainer>
  );
}
