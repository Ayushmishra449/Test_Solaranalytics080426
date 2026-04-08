// Simple React wrapper around window.echarts for this UMD setup.
// Usage:
//   h(window.EChart, { option, style: { height: 300 }, onEvents: { click: fn } })

const { useRef, useEffect } = React;

window.EChart = function EChart(props) {
  const h = React.createElement;
  const { option, theme, style, className, onEvents, resizeWithWindow = true } = props;
  const domRef = useRef(null);
  const chartRef = useRef(null);

  // Init + dispose
  useEffect(() => {
    if (!domRef.current || !window.echarts) return;

    let chart = chartRef.current;
    if (!chart) {
      chart = window.echarts.init(domRef.current, theme || null);
      chartRef.current = chart;
    }

    if (option) {
      chart.setOption(option, { notMerge: false, lazyUpdate: true, replaceMerge: ['series'] });
    }

    if (onEvents && chart) {
      Object.keys(onEvents).forEach((evt) => {
        chart.off(evt);
        chart.on(evt, onEvents[evt]);
      });
    }

    let handleResize;
    if (resizeWithWindow && chart) {
      handleResize = () => {
        try { chart.resize(); } catch (e) {}
      };
      window.addEventListener('resize', handleResize);
    }

    return () => {
      if (handleResize) window.removeEventListener('resize', handleResize);
      if (chartRef.current) {
        try { chartRef.current.dispose(); } catch (e) {}
        chartRef.current = null;
      }
    };
  }, [option, theme, onEvents, resizeWithWindow]);

  // Update option without re‑init when props change
  useEffect(() => {
    const chart = chartRef.current;
    if (chart && option) {
      chart.setOption(option, { notMerge: false, lazyUpdate: true, replaceMerge: ['series'] });
    }
  }, [option]);

  return h('div', {
    ref: domRef,
    className: className || '',
    style: Object.assign({ width: '100%', height: 300 }, style || {}),
  });
};

