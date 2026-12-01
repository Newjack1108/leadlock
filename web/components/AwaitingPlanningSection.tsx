'use client';

import { useState } from 'react';
import { Card, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
import { Clock, HourglassIcon } from 'lucide-react';
import type { Quote } from '@/lib/types';
import { toast } from 'sonner';
import { updateQuoteAwaitingPlanning } from '@/lib/api';

interface AwaitingPlanningSectionProps {
  quote: Quote;
  onUpdate: () => void;
  users?: Array<{ id: number; full_name: string }>;
}

export default function AwaitingPlanningSection({
  quote,
  onUpdate,
  users = [],
}: AwaitingPlanningSectionProps) {
  const [expanded, setExpanded] = useState(quote.awaiting_planning_permission || false);
  const [note, setNote] = useState(quote.awaiting_planning_permission_note || '');
  const [expectedDate, setExpectedDate] = useState(
    quote.awaiting_planning_permission_expected_decision_date || ''
  );
  const [saving, setSaving] = useState(false);

  const handleToggle = async (enabled: boolean) => {
    try {
      setSaving(true);
      await updateQuoteAwaitingPlanning(quote.id, {
        awaiting_planning_permission: enabled,
        note: enabled ? (note.trim() || null) : null,
        expected_decision_date: enabled ? (expectedDate.trim() || null) : null,
      });
      toast.success(
        enabled
          ? 'Quote marked as awaiting planning permission. All chase reminders paused.'
          : 'Planning permission flag cleared. Chase reminders resumed.'
      );
      onUpdate();
      setExpanded(enabled);
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to update planning permission status');
    } finally {
      setSaving(false);
    }
  };

  const setterUser = users.find((u) => u.id === quote.awaiting_planning_permission_set_by_id);
  const setAt = quote.awaiting_planning_permission_set_at
    ? new Date(quote.awaiting_planning_permission_set_at).toLocaleString('en-GB', {
        dateStyle: 'short',
        timeStyle: 'short',
      })
    : null;

  return (
    <Card className={quote.awaiting_planning_permission ? 'border-amber-300 bg-amber-50/50' : ''}>
      <CardContent className="p-4">
        <div className="flex items-start justify-between gap-4">
          <div className="flex-1">
            <div className="flex items-center gap-2 mb-2">
              <HourglassIcon className="h-5 w-5 text-amber-600" />
              <Label className="text-base font-semibold cursor-pointer" htmlFor="planning-toggle">
                Awaiting Planning Permission
              </Label>
              {quote.awaiting_planning_permission && (
                <Badge className="bg-amber-100 text-amber-900 border-amber-300">Active</Badge>
              )}
            </div>
            <p className="text-sm text-muted-foreground mb-3">
              Pause all automatic follow-ups and reminders while awaiting planning decision.
            </p>

            {quote.awaiting_planning_permission && setterUser && setAt && (
              <p className="text-xs text-muted-foreground mb-3">
                Set by {setterUser.full_name} on {setAt}
              </p>
            )}

            {(expanded || quote.awaiting_planning_permission) && (
              <div className="space-y-3 mt-3">
                <div>
                  <Label htmlFor="planning-note" className="text-sm">
                    Note (optional)
                  </Label>
                  <Textarea
                    id="planning-note"
                    placeholder="e.g., 'Application submitted Dec 1, 2026'"
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                    disabled={saving || !quote.awaiting_planning_permission}
                    rows={2}
                    className="mt-1"
                  />
                </div>
                <div>
                  <Label htmlFor="planning-date" className="text-sm flex items-center gap-1">
                    <Clock className="h-3 w-3" />
                    Expected Decision Date (optional)
                  </Label>
                  <Input
                    id="planning-date"
                    type="date"
                    value={expectedDate}
                    onChange={(e) => setExpectedDate(e.target.value)}
                    disabled={saving || !quote.awaiting_planning_permission}
                    className="mt-1 w-full md:w-64"
                  />
                  <p className="text-xs text-muted-foreground mt-1">
                    You'll get a reminder to check in on or after this date
                  </p>
                </div>
              </div>
            )}
          </div>

          <div className="flex flex-col gap-2">
            {!quote.awaiting_planning_permission && (
              <>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setExpanded(!expanded)}
                  disabled={saving}
                  className="w-32"
                >
                  {expanded ? 'Cancel' : 'Set Flag'}
                </Button>
                {expanded && (
                  <Button
                    size="sm"
                    onClick={() => handleToggle(true)}
                    disabled={saving}
                    className="w-32 bg-amber-600 hover:bg-amber-700"
                  >
                    {saving ? 'Saving...' : 'Confirm'}
                  </Button>
                )}
              </>
            )}
            {quote.awaiting_planning_permission && (
              <>
                <Button
                  size="sm"
                  onClick={() => handleToggle(true)}
                  disabled={saving}
                  variant="outline"
                  className="w-32"
                >
                  {saving ? 'Updating...' : 'Update'}
                </Button>
                <Button
                  size="sm"
                  variant="destructive"
                  onClick={() => handleToggle(false)}
                  disabled={saving}
                  className="w-32"
                >
                  {saving ? 'Clearing...' : 'Clear Flag'}
                </Button>
              </>
            )}
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
