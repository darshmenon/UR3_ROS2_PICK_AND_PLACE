% Octave/MATLAB plots of the CSVs written by plot_all.py. Headless: env -u DISPLAY octave-cli testing/plot_all.m
% Plain single-colour style, line styles tell series apart.
try, graphics_toolkit("gnuplot"); catch, end
here = fileparts(mfilename('fullpath'));
od = fullfile(here, '_out'); ad = fullfile(here, '..', 'assets');
ls_ = {'-', '--', ':', '-.'};
c = [0.15 0.35 0.6];

function d = load_csv(f)
  d = dlmread(f, ',', 1, 0);
end

function fig(od, ad, name, cols, labels, ylab, ttl, target)
  d = dlmread(fullfile(od, [name '.csv']), ',', 1, 0);
  f = figure('visible', 'off');
  hold on;
  ls_ = {'-', '--', ':', '-.'};
  for i = 1:numel(cols)
    plot(d(:,1), d(:,cols(i)), 'Color', [0.15 0.35 0.6], 'LineStyle', ls_{mod(i-1,4)+1}, 'LineWidth', 1.5);
  end
  if ~isempty(target), plot([d(1,1) d(end,1)], [target target], 'k:'); end
  xlabel('time (s)'); ylabel(ylab); title(ttl); legend(labels, 'Location', 'northeast'); grid on;
  print(f, fullfile(ad, [name '_octave.png']), '-dpng'); close(f);
end

fig(od, ad, 'sweep_selection', [2 4 6], {'z force only','all axes force','all axes position'}, 'z contact force (N)', 'z force by selection', 5);
fig(od, ad, 'sweep_stiffness', [2 3 4 5], {'1 kN/m','5 kN/m','20 kN/m','100 kN/m'}, 'z contact force (N)', 'Press force vs wall stiffness', 5);
fig(od, ad, 'sweep_latency', [2 3 4 5], {'0 ms','5 ms','15 ms','30 ms'}, 'z contact force (N)', 'Press force vs wrench latency', 5);
fig(od, ad, 'sweep_damping', [2 3 4 5], {'60','100','150','300 N s/m'}, 'z contact force (N)', 'Press force vs admittance damping', 5);
fig(od, ad, 'sweep_speed', [2 3 4 5], {'0.01','0.02','0.05','0.1 m/s'}, 'z contact force (N)', 'Press force vs approach speed limit', 5);
fig(od, ad, 'sweep_mass', [2 3 4 5], {'0.5','1','2','5 kg'}, 'z contact force (N)', 'Press force vs virtual mass', 5);
fig(od, ad, 'rot_admittance', [2 3 4], {'1.5','3','6 N m s/rad'}, 'tool rotation about z (deg)', 'Rotational admittance, 0.3 Nm from 1 to 4 s', []);
fig(od, ad, 'compare_controllers', [2 3 4], {'position (stiff)','impedance (soft)','admittance 5 N'}, 'z contact force (N)', 'Wall moves +-1 mm: force by controller', []);

s = load_csv(fullfile(od, 'spiral_search.csv'));
f = figure('visible', 'off'); plot(s(:,1)*1000, s(:,2)*1000, 'Color', c, 'LineWidth', 1); axis equal; grid on;
xlabel('x (mm)'); ylabel('y (mm)'); title('Peg-in-hole spiral search');
print(f, fullfile(ad, 'spiral_search_octave.png'), '-dpng'); close(f);
disp('wrote *_octave.png to assets');
