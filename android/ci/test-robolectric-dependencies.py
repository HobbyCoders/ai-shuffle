#!/usr/bin/env python3
"""SDK-free contracts for hermetic Robolectric SDK resolution."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]


class RobolectricDependenciesTests(unittest.TestCase):
    def test_every_unit_test_uses_verified_local_jars(self):
        app = (ROOT / "android/app/build.gradle.kts").read_text()
        self.assertIn('apply(from = "../ci/robolectric.gradle.kts")', app)
        script = (ROOT / "android/ci/robolectric.gradle.kts").read_text()
        self.assertIn('tasks.withType<Test>().configureEach', script)
        self.assertIn('dependsOn(prepareRobolectricDependencies)', script)
        self.assertIn('systemProperty("robolectric.offline", "true")', script)
        self.assertIn('systemProperty("robolectric.dependency.dir", robolectricDependencyDir', script)
        self.assertIn('isTransitive = false', script)
        self.assertIn('configurations.detachedConfiguration', script)
        self.assertIn('robolectricJars.filterKeys { it !in reused }.values.flatMap { it.resolve() }', script)
        self.assertIn('java.security.MessageDigest.getInstance("SHA-256")', script)
        self.assertIn('check(actual == expected)', script)
        # A restored CI copy is reused only when its bytes match the pin.
        self.assertIn('if (sha256(jar) == expected) {\n                reused[coordinate] = jar', script)
        self.assertLess(script.index('reused[coordinate] = jar'), script.index('copy {'))
        self.assertIn('TestExceptionFormat.FULL', script)
        self.assertIn('showExceptions = true', script)
        self.assertIn('showCauses = true', script)
        # Validation must happen on cache hits too, not just on downloads.
        self.assertNotIn('outputs.', script)
        self.assertLess(script.index('check(actual == expected)'), script.index('copy {'))


if __name__ == "__main__":
    unittest.main()
