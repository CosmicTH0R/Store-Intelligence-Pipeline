import React, { useEffect, useState } from 'react';
import { BarChart, Bar, XAxis, YAxis, Tooltip as RechartsTooltip, ResponsiveContainer, Cell } from 'recharts';
import { Activity, ShoppingBag, Users, AlertCircle, CheckCircle2 } from 'lucide-react';

interface Metrics {
  pipeline_status: string;
  traffic: { unique_visitor_sessions: number };
  transactions: { unique_billable_transactions: number };
  conversion: { rate_pct: string };
}

interface FunnelStep {
  zone_id: string;
  unique_visitors: number;
}

interface Funnel {
  funnel: FunnelStep[];
}

function App() {
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [funnelData, setFunnelData] = useState<FunnelStep[]>([]);
  const [error, setError] = useState<string | null>(null);

  const fetchData = async () => {
    try {
      const [metricsRes, funnelRes] = await Promise.all([
        fetch('/api/metrics'),
        fetch('/api/funnel')
      ]);
      
      if (!metricsRes.ok || !funnelRes.ok) throw new Error('Failed to fetch data');
      
      const metricsJson = await metricsRes.json();
      const funnelJson = await funnelRes.json();
      
      setMetrics(metricsJson);
      if (funnelJson.funnel_stages) {
        // Handle standard response format
        setFunnelData(funnelJson.funnel_stages.map((stage: any) => ({
          zone_id: stage.label,
          unique_visitors: stage.count
        })));
      } else if (funnelJson.funnel) {
        setFunnelData(funnelJson.funnel);
      }
      setError(null);
    } catch (err) {
      console.error(err);
      setError('Connection Lost');
    }
  };

  useEffect(() => {
    fetchData();
    const interval = setInterval(fetchData, 5000);
    return () => clearInterval(interval);
  }, []);

  const formatZoneName = (zone: string) => {
    return zone.replace(/_/g, ' ').toUpperCase();
  };

  const chartData = funnelData.map(step => ({
    name: step.zone_id.includes(' - ') ? step.zone_id.split(' - ')[0] : formatZoneName(step.zone_id),
    visitors: step.unique_visitors,
  }));

  // Prevent re-sorting to keep pipeline funnel order intact, or sort if needed
  // funnel naturally comes in pipeline order

  return (
    <div className="app-container">
      {/* Header */}
      <header className="header">
        <div className="header-brand">
          <div className="logo-icon">
            <Activity color="white" size={24} />
          </div>
          <h1 className="header-title">Store Intelligence</h1>
        </div>
        
        <div className="status-badge">
          {error ? (
            <><AlertCircle size={16} className="text-red" /><span>{error}</span></>
          ) : metrics?.pipeline_status === 'active' ? (
            <><CheckCircle2 size={16} className="text-emerald" /><span>Pipeline Active</span></>
          ) : (
            <><Activity size={16} className="text-amber animate-pulse" /><span>Processing...</span></>
          )}
        </div>
      </header>

      {/* KPI Grid */}
      <div className="bento-grid">
        <div className="glass-panel kpi-card stagger-1">
          <div className="kpi-label">
            <Users size={20} />
            Total Traffic
          </div>
          <div className="kpi-value">
            {metrics?.traffic?.unique_visitor_sessions || 0}
          </div>
        </div>

        <div className="glass-panel kpi-card stagger-2">
          <div className="kpi-label">
            <ShoppingBag size={20} />
            Transactions
          </div>
          <div className="kpi-value">
            {metrics?.transactions?.unique_billable_transactions || 0}
          </div>
        </div>

        <div className="glass-panel kpi-card stagger-3" style={{ border: '1px solid rgba(99, 102, 241, 0.3)', background: 'rgba(99, 102, 241, 0.05)' }}>
          <div className="kpi-label text-indigo glow-indigo">
            <Activity size={20} />
            Conversion Rate
          </div>
          <div className="kpi-value gradient-text">
            {metrics?.conversion?.rate_pct || '0%'}
          </div>
        </div>
      </div>

      {/* Charts Grid */}
      <div className="bento-grid">
        <div className="glass-panel chart-card-large stagger-4">
          <h2 className="card-title">Visitor Funnel</h2>
          <p className="card-subtitle">Progression through store zones</p>
          
          <div className="chart-container">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chartData} layout="vertical" margin={{ top: 0, right: 30, left: 40, bottom: 0 }}>
                <XAxis type="number" hide />
                <YAxis dataKey="name" type="category" axisLine={false} tickLine={false} tick={{ fill: '#a1a1aa', fontSize: 13, fontFamily: 'Outfit' }} />
                <RechartsTooltip cursor={{ fill: 'rgba(255,255,255,0.05)' }} />
                <Bar dataKey="visitors" radius={[0, 6, 6, 0]} barSize={36}>
                  {chartData.map((entry, index) => (
                    <Cell key={`cell-${index}`} fill={`rgba(99, 102, 241, ${Math.max(0.4, 1 - index * 0.15)})`} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="glass-panel chart-card-small stagger-5">
          <h2 className="card-title">Zone Traffic</h2>
          <p className="card-subtitle">Total visits per zone</p>
          
          <div className="chart-container">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chartData} margin={{ top: 20, right: 0, left: 0, bottom: 0 }}>
                <XAxis dataKey="name" axisLine={false} tickLine={false} tick={{ fill: '#a1a1aa', fontSize: 11, fontFamily: 'Outfit' }} />
                <YAxis hide />
                <RechartsTooltip cursor={{ fill: 'rgba(255,255,255,0.05)' }} />
                <Bar dataKey="visitors" radius={[6, 6, 0, 0]} barSize={48}>
                  {chartData.map((entry, index) => (
                    <Cell key={`cell-${index}`} fill={`rgba(16, 185, 129, ${Math.max(0.4, 1 - index * 0.1)})`} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>
    </div>
  );
}

export default App;
