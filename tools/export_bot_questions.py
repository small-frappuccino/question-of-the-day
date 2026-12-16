"""Run the unified historical export under the old command name."""

if __package__:
    from .export_question_feedback import main
else:
    from export_question_feedback import main


if __name__ == "__main__":
    main()
