import React, { useEffect, useRef } from 'react';
import './notice.css';

export function Notice({ children, kind = 'info', scroll = true, className = '' }: { children: React.ReactNode; kind?: 'error' | 'success' | 'info'; scroll?: boolean; className?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const text = typeof children === 'string' ? children : '';
  useEffect(() => {
    if (!scroll || !ref.current?.scrollIntoView) return;
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    ref.current.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'nearest', inline: 'nearest' });
  }, [scroll, text]);
  return <div ref={ref} className={`dpo-notice dpo-notice-${kind} ${className}`} role={kind === 'error' ? 'alert' : 'status'} aria-live={kind === 'error' ? 'assertive' : 'polite'}>{children}</div>;
}
