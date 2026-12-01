import unittest
from pathlib import Path


WORKFLOW = Path(__file__).parents[1] / "examples" / "workflows" / "fetch-reddit.yml"


class RedditWorkflowTests(unittest.TestCase):
    def test_workflow_is_bounded_and_requires_postgres(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('cron: "37 */6 * * *"', workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("TACTICIAN_DATABASE_URL: ${{ secrets.TACTICIAN_DATABASE_URL }}", workflow)
        self.assertIn("REDDIT_CLIENT_ID: ${{ secrets.REDDIT_CLIENT_ID }}", workflow)
        self.assertIn("REDDIT_CLIENT_SECRET: ${{ secrets.REDDIT_CLIENT_SECRET }}", workflow)
        self.assertIn('REDDIT_SUBREDDITS: "CompetitiveTFT,TeamfightTactics"', workflow)
        self.assertIn('REDDIT_POST_LIMIT: "10"', workflow)
        self.assertIn('REDDIT_COMMENT_LIMIT: "200"', workflow)
        self.assertIn('REDDIT_COMMENT_DEPTH: "8"', workflow)
        self.assertIn("python scripts/fetch_reddit.py --require-postgres", workflow)
        self.assertNotIn("REDDIT_SUBREDDIT: CompetitiveTFT", workflow)
        self.assertNotIn("contents: write", workflow)


if __name__ == "__main__":
    unittest.main()
