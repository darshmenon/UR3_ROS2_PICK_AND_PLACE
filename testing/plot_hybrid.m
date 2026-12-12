% Plots testing/_out/hybrid.csv written by plot_hybrid.py (hybrid force/position admittance demo). MATLAB and Octave.
here = fileparts(mfilename('fullpath'));
d = dlmread(fullfile(here, '_out', 'hybrid.csv'), ',', 1, 0);   % columns: t x z fz
t = d(:,1); x = d(:,2); fz = d(:,4);
f = figure('Position', [100 100 900 340]);
subplot(1,2,1); plot(t, fz, 'LineWidth', 1.5); hold on; plot([t(1) t(end)], [5 5], '--k');
xlabel('time (s)'); ylabel('z contact force (N)'); title('Force axis (z) holds 5 N'); grid on;
subplot(1,2,2); plot(t, x*1000, 'r', 'LineWidth', 1.5); hold on; plot(t, 50*min(t/6,1), '--k');
xlabel('time (s)'); ylabel('x (mm)'); title('Position axis (x) tracks reference'); grid on;
print(f, fullfile(here, '..', 'assets', 'hybrid_force_position_matlab.png'), '-dpng');
fprintf('final fz %.2f N, final x %.1f mm\n', fz(end), x(end)*1000);
