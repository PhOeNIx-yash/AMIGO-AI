import type { Variants, Transition } from "motion/react";

/**
 * Centralized Amigo Motion Token System
 * Durations stay crisp and desktop-native (Linear / Raycast cadence):
 * - micro:   120–160ms (buttons, toggles, hints, hover states)
 * - control: 180–220ms (popovers, cards, chips, message entries)
 * - view:    240–300ms (drawers, modals, tab/view crossfades)
 */
export const MOTION_DURATION = {
  micro: 0.14,
  control: 0.2,
  view: 0.24,
  exit: 0.16,
} as const;

export const MOTION_EASE = {
  /** Primary snappy deceleration for views, drawers, and slides */
  snappy: [0.16, 1, 0.3, 1] as const,
  /** Subtle spring-like settle ONLY for small toggles, checks, and badges */
  settle: [0.34, 1.56, 0.64, 1] as const,
  /** Crisp exit curve */
  exit: [0.4, 0, 1, 1] as const,
};

export const MOTION_SPRING = {
  /** Sliding tab / segmented control pill indicator */
  indicator: { type: "spring", stiffness: 520, damping: 38, mass: 0.7 } as Transition,
  /** Toggle switch thumb with subtle elastic settle */
  toggle: { type: "spring", stiffness: 580, damping: 32, mass: 0.55 } as Transition,
  /** Small badge / checkmark pop-in */
  pop: { type: "spring", stiffness: 500, damping: 30 } as Transition,
};

/** Capped stagger delay so long lists never feel sluggish */
export function staggerDelay(index: number, step = 0.028, maxDelay = 0.18): number {
  return Math.min(Math.max(0, index) * step, maxDelay);
}

export const scaleFade: Variants = {
  hidden: { opacity: 0, scale: 0.97 },
  show: {
    opacity: 1,
    scale: 1,
    transition: { duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy },
  },
  exit: {
    opacity: 0,
    scale: 0.97,
    transition: { duration: MOTION_DURATION.exit, ease: MOTION_EASE.exit },
  },
};

export const panelFade: Variants = {
  hidden: { opacity: 0, y: 6 },
  show: {
    opacity: 1,
    y: 0,
    transition: { duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy },
  },
  exit: {
    opacity: 0,
    y: -4,
    transition: { duration: MOTION_DURATION.exit, ease: MOTION_EASE.exit },
  },
};

export const listItemEnter: Variants = {
  hidden: { opacity: 0, y: 8 },
  show: {
    opacity: 1,
    y: 0,
    transition: { duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy },
  },
  exit: {
    opacity: 0,
    y: -4,
    transition: { duration: MOTION_DURATION.micro, ease: MOTION_EASE.exit },
  },
};

export const staggerContainer: Variants = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.03 } },
};

export const staggerItem: Variants = {
  hidden: { opacity: 0, y: 6 },
  show: {
    opacity: 1,
    y: 0,
    transition: { duration: MOTION_DURATION.control, ease: MOTION_EASE.snappy },
  },
};

export const popIn: Variants = {
  hidden: { opacity: 0, y: -4, scale: 0.96 },
  show: { opacity: 1, y: 0, scale: 1, transition: MOTION_SPRING.pop },
  exit: {
    opacity: 0,
    y: -4,
    scale: 0.96,
    transition: { duration: MOTION_DURATION.micro, ease: MOTION_EASE.exit },
  },
};

export const fluidSpring: Transition = MOTION_SPRING.indicator;
export const popSpring: Transition = MOTION_SPRING.pop;
export const getTransition = (transition: Transition) => transition;
